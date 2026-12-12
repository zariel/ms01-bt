# MT7922 Bluetooth USB captures

## Device

k8s-1's Bluetooth controller is the USB half of a MediaTek MT7922 combo card at
USB path `3-10` (bus 3, high speed).

| Field | Value |
| --- | --- |
| VID:PID | `0e8d:c616` ("MediaTek Inc." / "Wireless_Device") |
| bcdDevice | `0x0100` |
| Firmware | `mediatek/BT_RAM_CODE_MT7922_1_1_hdr.bin`, build 20260724143815 |

Interfaces, all class `0xe0`:

| Interface | Endpoints | Use |
| --- | --- | --- |
| 0 | `0x02` bulk out, `0x81` interrupt in, `0x82` bulk in | HCI ACL and events |
| 1 | `0x03` / `0x83` isochronous | SCO |
| 2 | `0x0a` / `0x8a` interrupt | MediaTek vendor channel |

HCI commands and WMT commands are class control-OUT transfers on EP0
(`bmRequestType 0x20`).

## `mt7922-warm-rebind.pcap`

This is usbmon bus 3 on 2026-12-11. It covers `btusb` being unbound from and
rebound to `3-10:1.0` while bluetoothd ran, with the chip already holding
firmware. Filter on `usb.device_address==3`.

The sequence matches Linux `btmtk_usb_setup` and `btmtk_setup_firmware_79xx`:

1. **Register reads.** Vendor control-IN `0xC0`, `bRequest 0x63`, wValue = reg>>16, wIndex = reg&0xffff, 4 bytes LE:
   - `0x80000008` returns `0`, so the chip is not an MT7663.
   - `0x70010200` returns `0x7922`, the dev_id.
   - `0x80021004` returns `0x8a00`, the fw_version. (fw_version & 0xff) + 1 = 1 gives `_1_1`.
   - `0x70010020` returns `0`, so flavour bit 7 is clear.
2. **Per firmware section** (there are two), a WMT PATCH_DWNLD query. The HCI command is `0xfc6f`, plen `0x3a`: WMT header `01 01 3600 00`, then `00`, then the 52-byte `bin_info_spec`. Replies come from polling vendor control-IN `0xC0`, `bRequest 0x01`, wValue `0x30`, length 64; an empty reply means poll again. The reply was `e4 05 02 01 0100 02`, and flag 2 means DONE, so the section download was skipped.
3. **Endpoint reset option.** Vendor control-OUT `0x5E`, `bRequest 0x02`, register `0x74011890` = `0x00010001`.
4. **WMT FUNC_CTRL on.** `6f fc 06 01 06 0200 00 01` → `e4 05 02 06 0100 00`.
5. **Standard HCI init** from bluetoothd follows.

Setup took about 130 ms here, against about 2.8 s on a cold boot. The
download path, with UNDONE replies and 250-byte chunks flagged 1/2/3, is in
`mt7922-cold-kernel.pcap`.

## `mt7922-cold-kernel.pcap`, 2026-12-12

Cut from a `usbmon3` recording in the lab pod (`lab/`), filtered to the
controller (address 3) and the root hub's port-reset requests.

It shows `probe --subsys-reset`, then Linux btusb downloading the firmware
into the cold chip. Both queries reply UNDONE (`e4 05 02 01 0100 00`), the
download takes 2,072 WMT commands in 2.78 s, and FUNC_CTRL, `btmtk`'s ISO
interface setup (SET_INTERFACE 2 alt 1, vendor command `0xfd98`) and the
standard HCI init follow.

Every chunk reply is `e4 05 02 01 0100 00`. The subsystem reset alone discards
the RAM firmware; a USB port reset alone keeps it. No WMT or vendor event
arrived on interrupt endpoint `0x81`.

Bumble's own cold download, recorded in the same run, matched the kernel's
byte for byte. That capture is not published, because it includes a scan of
the advertisers nearby.
