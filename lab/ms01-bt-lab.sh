# Steps of the hardware validation (plan phase 4), run inside the privileged
# lab pod on k8s-1 as `ms01-bt-lab <step>`. Run `start` first so that usbmon
# and the kernel log are recorded across every later step, and `stop` last.
# Each step appends a timestamped marker to $OUT/markers.log, so the single
# capture can be split per step afterwards.

OUT=${OUT:-/work/out}
VID=0e8d
PID=c616
mkdir -p "$OUT"

mark() {
  echo "$(date -u +%FT%T.%NZ) $*" | tee -a "$OUT/markers.log"
}

# Prints the sysfs name of the controller, such as 3-10.
device() {
  local dev
  for dev in /sys/bus/usb/devices/*; do
    if [[ -f $dev/idVendor && $(<"$dev/idVendor") == "$VID" && $(<"$dev/idProduct") == "$PID" ]]; then
      basename "$dev"
      return
    fi
  done
  return 1
}

# Waits for the controller to enumerate and be configured, after a USB reset.
wait_device() {
  local dev
  for _ in $(seq 100); do
    if dev=$(device) && [[ -e /sys/bus/usb/devices/$dev:1.0 ]]; then
      return
    fi
    sleep 0.1
  done
  echo "the controller did not enumerate" >&2
  return 1
}

hci_driver() {
  local dev link
  dev=$(device)
  link=/sys/bus/usb/devices/$dev:1.0/driver
  if [[ -e $link ]]; then basename "$(readlink "$link")"; else echo none; fi
}

hci_devices() {
  find /sys/class/bluetooth -mindepth 1 -maxdepth 1 -printf "%f " 2>/dev/null || true
}

probe() {
  python -m ms01_bt.probe --firmware-dir "$FIRMWARE_DIR" "$@"
}

state() {
  local dev
  dev=$(device)
  echo "device $dev: bus $(<"/sys/bus/usb/devices/$dev/busnum") devnum $(<"/sys/bus/usb/devices/$dev/devnum")"
  for iface in /sys/bus/usb/devices/"$dev":1.*; do
    local driver=none
    [[ -e $iface/driver ]] && driver=$(basename "$(readlink "$iface/driver")")
    echo "  $(basename "$iface"): $driver"
  done
  if [[ -d /sys/module/btusb ]]; then echo "btusb loaded"; else echo "btusb not loaded"; fi
  echo "hci devices: $(hci_devices)"
}

case ${1:-} in
  start)
    bus=$(<"/sys/bus/usb/devices/$(device)/busnum")
    # Detached and with no inherited descriptors, so that they outlive the
    # kubectl exec session that starts them.
    setsid tcpdump -i "usbmon$bus" -s 0 -U -w "$OUT/usbmon.pcap" </dev/null >"$OUT/tcpdump.log" 2>&1 &
    echo $! >"$OUT/tcpdump.pid"
    setsid dmesg --follow --time-format iso </dev/null >"$OUT/kmsg.log" 2>&1 &
    echo $! >"$OUT/dmesg.pid"
    sleep 1
    mark start
    state | tee "$OUT/state-start.txt"
    sha256sum "$FIRMWARE_DIR/mediatek/BT_RAM_CODE_MT7922_1_1_hdr.bin" \
      /host/firmware/mediatek/BT_RAM_CODE_MT7922_1_1_hdr.bin* 2>&1 | tee "$OUT/firmware.sha256"
    ;;

  # 4.1: Bumble brings up the chip that the kernel left warm.
  warm)
    mark warm
    if [[ $(hci_driver) == btusb ]]; then
      echo "$(device):1.0" >/sys/bus/usb/drivers/btusb/unbind
    fi
    state
    probe --scan "${SCAN:-15}" --snoop "$OUT/bumble-warm.btsnoop" 2>&1 | tee "$OUT/bumble-warm.log"
    ;;

  # 4.2: the kernel downloads the firmware into a cold chip.
  kernel-cold)
    mark kernel-cold reset
    probe --subsys-reset 2>&1 | tee "$OUT/kernel-cold-reset.log"
    wait_device
    if [[ $(hci_driver) != btusb ]]; then
      mark kernel-cold bind
      echo "$(device):1.0" >/sys/bus/usb/drivers/btusb/bind
    fi
    for _ in $(seq 150); do
      [[ -n $(hci_devices) ]] && break
      sleep 0.1
    done
    sleep 5
    mark kernel-cold finished
    state
    ;;

  # 4.3: Bumble downloads the firmware into a cold chip.
  bumble-cold)
    mark bumble-cold rmmod
    if [[ -d /sys/module/btusb ]]; then rmmod btusb; fi
    mark bumble-cold reset
    probe --subsys-reset 2>&1 | tee "$OUT/bumble-cold-reset.log"
    wait_device
    state
    mark bumble-cold probe
    probe --scan "${SCAN:-15}" --snoop "$OUT/bumble-cold.btsnoop" 2>&1 | tee "$OUT/bumble-cold.log"
    ;;

  # Bumble finds the firmware it loaded itself.
  bumble-rewarm)
    mark bumble-rewarm
    probe --scan "${SCAN:-5}" --snoop "$OUT/bumble-rewarm.btsnoop" 2>&1 | tee "$OUT/bumble-rewarm.log"
    ;;

  stop)
    mark stop
    sleep 1
    kill "$(<"$OUT/tcpdump.pid")" "$(<"$OUT/dmesg.pid")" || true
    sleep 1
    state | tee "$OUT/state-stop.txt"
    ls -l "$OUT"
    ;;

  # Plan phase 6: the proxy against lab/proxy_check.py, which plays
  # matterjs-server up to the BTP handshake with a device in pairing mode.
  proxy-check)
    shift
    mark proxy-check
    python -m lab.proxy_check "$@" >"$OUT/proxy-check.log" 2>&1 &
    check=$!
    sleep 1
    python -m ms01_bt.proxy ws://127.0.0.1:8765/ble --firmware-dir "$FIRMWARE_DIR" \
      --snoop "$OUT/proxy.btsnoop" --log-level DEBUG >"$OUT/proxy.log" 2>&1 &
    proxy=$!
    status=0
    wait "$check" || status=$?
    # SIGTERM lets the proxy release the peripheral and flush the snoop.
    kill -TERM "$proxy"
    wait "$proxy" || true
    cat "$OUT/proxy-check.log"
    exit "$status"
    ;;

  state) state ;;
  probe) shift; probe "$@" ;;

  *)
    echo "usage: ms01-bt-lab start|warm|kernel-cold|bumble-cold|bumble-rewarm|stop|state|probe ARGS|proxy-check ARGS" >&2
    exit 2
    ;;
esac
