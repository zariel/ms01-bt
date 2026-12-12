# Hardware validation on k8s-1

The tooling for plan phase 4. `nix build .#lab` builds `ms01-bt-lab`, a
script with the driver, the pinned firmware, Python with Bumble, `tcpdump` and
`kmod`. There is no registry for a lab image, so the pods run plain Debian and
receive the script's Nix closure over `kubectl exec`.

| File | Use |
| --- | --- |
| `pod.yaml` | Privileged pod on k8s-1 that unbinds and unloads `btusb`, resets the chip and records `usbmon` |
| `claim-pod.yaml` | Unprivileged pod that claims the controller through usb-dra |
| `ms01-bt-lab.sh` | The steps, run in the pod as `ms01-bt-lab <step>` |

Each pod needs the operator's approval for the task at hand, as `AGENTS.md`
requires. From the repository root, with `KUBECONFIG` set to home-ops'
kubeconfig:

```sh
nix build .#lab -o result-lab
kubectl apply -f lab/pod.yaml
kubectl -n kube-system wait --for=condition=Ready pod/ms01-bt-lab
nix-store -qR result-lab | tar -cz --mode=u+w -T - \
  | kubectl -n kube-system exec -i ms01-bt-lab -- tar -C / --no-same-owner -xz
kubectl -n kube-system exec ms01-bt-lab -- ln -s "$(readlink -f result-lab)" /nix/lab

for step in start warm kernel-cold bumble-cold bumble-rewarm stop; do
  kubectl -n kube-system exec ms01-bt-lab -- ms01-bt-lab "$step"
done
kubectl -n kube-system cp ms01-bt-lab:/work/out <scratch>/phase4
kubectl delete -f lab/pod.yaml
```

Run the steps one at a time and check each result before the next:

1. `start` records `usbmon` and the kernel log for the whole run, and the
   hashes of the pinned and the host's firmware.
2. `warm` unbinds `btusb` and runs the probe against the warm chip.
3. `kernel-cold` resets the chip and lets `btusb` download the firmware,
   binding it explicitly if the reset does not.
4. `bumble-cold` unloads `btusb`, resets the chip and runs the probe, so
   Bumble downloads the firmware.
5. `bumble-rewarm` runs the probe again on the firmware Bumble loaded.

`/work/out/markers.log` timestamps each step, to split `usbmon.pcap` by step. Cut
the steps worth keeping into `usb-proto/` with `editcap -A/-B` and
`tshark -F pcap -Y usb.device_address==<dev>`, which keeps them in the classic
pcap format `tests/usbmon.py` reads.
`btusb` cannot be reloaded from the pod, which does not mount the host's
modules, so `kernel-cold` must run before `bumble-cold`.

The claim pod follows the same copy steps with `claim-pod.yaml` and the pod
`ms01-bt-claim`, then runs `ms01-bt-lab probe --scan 10`. Its scheduling
allocates the claim, so it uses a `nodeSelector` rather than `nodeName`. usb-dra
gives the container only the device node, `/dev/bus/usb/<bus>/<dev>`, named
in `USB_DEVNODE`; libusb needs nothing else.

The proxy check (plan phase 6) runs in the claim pod with a Matter device in
pairing mode near k8s-1. A device advertises for BLE commissioning only for a
window after power-on or a factory reset, often 15 minutes:

```sh
kubectl -n kube-system exec ms01-bt-claim -- ms01-bt-lab proxy-check --wait 900
```

`lab/proxy_check.py` plays matterjs-server: it scans for `fff6`, connects,
discovers the Matter service, reads C3 when the advertisement announces
additional data, and runs the BTP handshake. It then unsubscribes C2 and
disconnects, so the device stays uncommissioned. `/work/out` keeps the check's
output, the proxy's DEBUG log and its snoop.
