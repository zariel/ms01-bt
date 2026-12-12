# ms01-bt

A BLE proxy for [matterjs-server](https://github.com/matter-js/matterjs-server)
that runs on the Bluetooth controller built into the Minisforum MS-01: the USB
half of a MediaTek MT7922 card (`0e8d:c616`). It lets matter.js commission
Matter devices over Bluetooth from a Kubernetes pod, without the kernel's
Bluetooth stack, host D-Bus or `hostNetwork`.

The proxy drives the controller from user space with
[Bumble](https://github.com/google/bumble) over libusb. Bumble has no MediaTek
driver, so `ms01_bt/mediatek.py` does what Linux's `btmtk` does: register
access, the WMT firmware download and enabling the Bluetooth function.
`ms01_bt/proxy.py` then serves matterjs-server's `/ble` WebSocket protocol,
version 1, as described in its
[`docs/ble-proxy-protocol.md`](https://github.com/matter-js/matterjs-server/blob/main/docs/ble-proxy-protocol.md).

## Image

`ghcr.io/zariel/ms01-bt` is built from the flake with Nix. It contains the
proxy, Python with Bumble, and the MT7922 firmware
(`mediatek/BT_RAM_CODE_MT7922_1_1_hdr.bin` from linux-firmware 20261019). Its
arguments are matterjs-server's `/ble` URL and, optionally, `--log-level` and
`--snoop FILE` for an HCI capture:

```sh
podman run ghcr.io/zariel/ms01-bt ws://matter-server.default.svc/ble --log-level DEBUG
```

matterjs-server must run with `--ble-proxy`. The proxy reconnects with
backoff whenever the WebSocket closes. It exits if the controller goes away,
and on SIGTERM it disconnects its peripherals and disables the Bluetooth
function. While scanning, it reports only what the server's filter asks for,
and it connects only to peripherals it has reported.

The container needs the controller's USB device node and nothing else. With
[usb-dra](https://github.com/jacaudi/usb-dra), a ResourceClaim on a
DeviceClass for `0e8d:c616` provides it. The image runs as user 65532. The node
keeps the host's owner and mode, typically `root:root 0664`, because usb-dra
sets none and containerd's `device_ownership_from_security_context` does not
apply to CDI devices. Give the pod group 0:

```yaml
securityContext:
  runAsNonRoot: true
  supplementalGroups: [0]
  seccompProfile:
    type: RuntimeDefault
containers:
  - name: proxy
    image: ghcr.io/zariel/ms01-bt:<version>
    args: [ws://matter-server.default.svc/ble]
    securityContext:
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities:
        drop: [ALL]
    resources:
      claims:
        - name: bt
```

The kernel's Bluetooth drivers (`bluetooth`, `btusb`, `btmtk`) must not bind
the controller. Blacklist them on the node.

## Development

```sh
nix develop -c python -m pytest   # or: nix flake check
nix build .#image                 # the image, as a docker-archive
```

The driver's tests replay usbmon captures of Linux bringing the chip up
(`usb-proto/`), which are their oracle. The proxy's tests run it on Bumble's
virtual link against a simulated Matter peripheral and a server that follows
the protocol document. `lab/` holds the tooling for testing on real hardware
in a Kubernetes pod.

## Licence

The code is under the MIT licence. `ms01_bt/mediatek.py` is derived from
Linux's `drivers/bluetooth/btmtk.c`, which MediaTek publishes under the ISC
licence, so it carries MediaTek's notice as well
([`LICENSES/ISC-btmtk.txt`](LICENSES/ISC-btmtk.txt)). The image contains
both notices beside the code, and MediaTek's firmware, which linux-firmware
distributes under `LICENCE.mediatek`, included beside the firmware file.
