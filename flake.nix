{
  description = "Bumble driver for the MS-01's MediaTek MT7922 Bluetooth controller";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs, ... }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      inherit (pkgs) lib;
      runtimePython = pkgs.python3.withPackages (ps: [
        ps.bumble
        ps.libusb1
      ]);
      python = pkgs.python3.withPackages (ps: [
        ps.bumble
        ps.libusb1
        ps.pytest
      ]);
      linuxFirmware = file: hash:
        pkgs.fetchurl {
          url = "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/${file}?h=20261019";
          name = baseNameOf file;
          inherit hash;
        };
      # The firmware build k8s-1 ran when usb-proto/mt7922-warm-rebind.pcap
      # was captured (build time 20260724143815).
      mt7922Firmware = linuxFirmware "mediatek/BT_RAM_CODE_MT7922_1_1_hdr.bin" "sha256-KZlC2+x9NK8DBnDqWfn3tP1cZOc4ueAVfXb03TvrGQ8=";
      # WHENCE: "Redistributable. See LICENCE.mediatek for details."
      mediatekLicence = linuxFirmware "LICENSES/LICENCE.mediatek" "sha256-qQ0/ZnBNhYiZRf7FUl6ndiJUnag6ztGqyZgoOD+PGAU=";
      firmwareDir = pkgs.linkFarm "mt7922-firmware" [
        {
          name = "mediatek/BT_RAM_CODE_MT7922_1_1_hdr.bin";
          path = mt7922Firmware;
        }
        {
          name = "LICENCE.mediatek";
          path = mediatekLicence;
        }
      ];
      source = fileset: lib.fileset.toSource { root = ./.; inherit fileset; };
      labSrc = source (lib.fileset.unions [
        ./ms01_bt
        ./lab/__init__.py
        ./lab/proxy_check.py
      ]);
      # Compiled ahead of time, for a read-only root filesystem. Unchecked
      # hashes, because the store resets every source file's mtime.
      proxySrc = pkgs.runCommand "ms01-bt-proxy-src" { } ''
        mkdir -p $out
        cp -r ${source ./ms01_bt}/ms01_bt $out/
        cp -r ${source (lib.fileset.unions [ ./LICENSE ./LICENSES ])}/{LICENSE,LICENSES} $out/
        chmod -R u+w $out
        ${runtimePython}/bin/python -m compileall -q --invalidation-mode unchecked-hash $out
      '';
    in
    {
      # The proxy for plan phase 7. Its argument is matterjs-server's /ble URL.
      packages.${system} = {
        image = pkgs.dockerTools.buildLayeredImage {
          name = "ms01-bt";
          tag = self.shortRev or "dirty";
          config = {
            Entrypoint = [
              "${runtimePython}/bin/python"
              "-m"
              "ms01_bt.proxy"
              "--firmware-dir"
              "${firmwareDir}"
            ];
            Env = [
              "PYTHONPATH=${proxySrc}"
              "PYTHONDONTWRITEBYTECODE=1"
              "PYTHONUNBUFFERED=1"
            ];
            # usb-dra's device node is 0664 root:root, so the pod adds group 0.
            User = "65532:65532";
            Labels = {
              "org.opencontainers.image.title" = "ms01-bt";
              "org.opencontainers.image.description" = "BLE proxy for matterjs-server on the MS-01's MT7922 controller";
              "org.opencontainers.image.revision" = self.rev or "dirty";
              "org.opencontainers.image.source" = "https://github.com/zariel/ms01-bt";
              "org.opencontainers.image.licenses" = "MIT AND ISC AND LicenseRef-LICENCE.mediatek";
            };
          };
        };

        # The hardware-validation tooling, copied as a Nix closure into the lab
        # pod on k8s-1 (see lab/README.md).
        lab = pkgs.writeShellApplication {
          name = "ms01-bt-lab";
          runtimeInputs = [
            python
            pkgs.coreutils
            pkgs.findutils
            pkgs.kmod
            pkgs.procps
            pkgs.tcpdump
            pkgs.util-linux
          ];
          runtimeEnv = {
            PYTHONPATH = "${labSrc}";
            FIRMWARE_DIR = "${firmwareDir}";
          };
          text = builtins.readFile ./lab/ms01-bt-lab.sh;
        };
      };

      checks.${system}.tests =
        pkgs.runCommand "ms01-bt-tests"
          {
            src = source (lib.fileset.unions [
              ./ms01_bt
              ./lab/__init__.py
              ./lab/proxy_check.py
              ./tests
              ./usb-proto
            ]);
            MT7922_FIRMWARE = mt7922Firmware;
          }
          ''
            cd $src
            ${python}/bin/python -m pytest -q -p no:cacheprovider
            touch $out
          '';

      devShells.${system}.default = pkgs.mkShell {
        packages = [
          python
          pkgs.wireshark-cli
        ];
        MT7922_FIRMWARE = mt7922Firmware;
      };
    };
}
