# ms01-bt

A BLE proxy for [matterjs-server](https://github.com/matter-js/matterjs-server)
and an ESPHome Bluetooth proxy for Home Assistant, both on the Bluetooth
controller built into the Minisforum MS-01: the USB half of a MediaTek MT7922
card (`0e8d:c616`). It lets matter.js commission Matter devices over Bluetooth
from a Kubernetes pod, without the kernel's Bluetooth stack, host D-Bus or
`hostNetwork`, and lets Home Assistant use the same controller for passive
scanning and active connections.

The proxy drives the controller from user space with
[Bumble](https://github.com/google/bumble) over libusb. Bumble has no MediaTek
driver, so `ms01_bt/mediatek.py` does what Linux's `btmtk` does: register
access, the WMT firmware download and enabling the Bluetooth function.
`ms01_bt/proxy.py` then serves matterjs-server's `/ble` WebSocket protocol,
version 1, as described in its
[`docs/ble-proxy-protocol.md`](https://github.com/matter-js/matterjs-server/blob/main/docs/ble-proxy-protocol.md).
`ms01_bt/esphome.py` serves ESPHome's native API, version 1.15, which Home
Assistant's ESPHome integration uses to add the proxy as a Bluetooth proxy.
`ms01_bt/radio.py` lets both share the one controller.

## Image

`ghcr.io/zariel/ms01-bt` is built from the flake with Nix. It contains the
proxy, Python with Bumble and aioesphomeapi, and the MT7922 firmware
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

### ESPHome proxy

`--esphome-port PORT` serves the native API for Home Assistant, alongside the
`/ble` proxy or alone. Give it `--name` (default `ms01-bt`), which Home
Assistant shows as the device name, and `--esphome-connections` (default 2),
the peripheral connections that ESPHome clients may hold. matterjs-server's
connections are not counted against them, so Home Assistant cannot starve
matter.js. The hardware's own limit on simultaneous connections has not been
measured, so the default is a guess.

The name is also the device's identity. Home Assistant keeps an ESPHome
device's MAC address as its identity and refuses a device at the same host
that reports another, so the proxy reports an address derived from the name
rather than the controller's, which changes whenever the pod opens another
node's radio. It reports the same address as its Bluetooth address, which
Home Assistant uses only to name the scanner but keys its Bluetooth entry and
saved advertisements on, so a move to another radio leaves none of them
behind. The controller's own address is in the proxy's log. Renaming the
proxy therefore makes it a different device, to be removed from Home
Assistant and added again. Several proxies each need their own name and their own address for
Home Assistant, which replicas of one Deployment behind one Service do not
have; a StatefulSet with `--name=$(POD_NAME)` and a headless Service gives
each pod both.

```sh
MS01_BT_NOISE_PSK=<base64 of 32 bytes> podman run ghcr.io/zariel/ms01-bt \
  ws://matter-server.default.svc/ble --esphome-port 6053
```

The API is encrypted with Noise, in the same way as ESPHome's, when the
environment variable `MS01_BT_NOISE_PSK` holds the base64 of a 32-byte key,
which Home Assistant asks for when it adds the device. Without it the API is
unencrypted and the proxy logs a warning. The proxy reports what Home
Assistant needs from a Bluetooth proxy: passive scanning, active connections
with remote caching, raw advertisements and scanner state and mode. It has no
pairing, cache clearing or connection parameters.

Both proxies scan through one controller. It scans while either wants it, and
actively if either does, which restarts the scan when the mode changes. A
connection attempt pauses the scan and runs alone, as ESPHome's proxies do, so
advertisements stop briefly while one is made.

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

The tests run the proxy on Bumble's virtual link against a simulated Matter
peripheral and a test-side server that follows the protocol document, and the
ESPHome proxy against aioesphomeapi's own client. They do not run
bleak-esphome or Home Assistant itself.

## Licence

The code is under the MIT licence. `ms01_bt/mediatek.py` is derived from
Linux's `drivers/bluetooth/btmtk.c`, which MediaTek publishes under the ISC
licence, so it carries MediaTek's notice as well
([`LICENSES/ISC-btmtk.txt`](LICENSES/ISC-btmtk.txt)). The image contains
both notices beside the code, and MediaTek's firmware, which linux-firmware
distributes under `LICENCE.mediatek`, included beside the firmware file.
