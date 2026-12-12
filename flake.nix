{
  description = "BLE proxy for matterjs-server on the MS-01's MediaTek MT7922 Bluetooth controller";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { self, nixpkgs, ... }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      inherit (pkgs) lib;
      runtimePackages = ps: [
        ps.aioesphomeapi
        ps.bumble
        ps.libusb1
        ps.noiseprotocol
      ];
      runtimePython = pkgs.python3.withPackages runtimePackages;
      python = pkgs.python3.withPackages (
        ps:
        runtimePackages ps
        ++ [
          ps.bleak-esphome
          ps.bluetooth-data-tools
          ps.habluetooth
          ps.pytest
        ]
      );
      linuxFirmware = file: hash:
        pkgs.fetchurl {
          url = "https://git.kernel.org/pub/scm/linux/kernel/git/firmware/linux-firmware.git/plain/${file}?h=20261019";
          name = baseNameOf file;
          inherit hash;
        };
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
      # The proxy. Its argument is matterjs-server's /ble URL.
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
      };

      checks.${system}.tests =
        pkgs.runCommand "ms01-bt-tests"
          {
            src = source (lib.fileset.unions [
              ./ms01_bt
              ./tests
            ]);
          }
          ''
            cd $src
            ${python}/bin/python -m pytest -q -p no:cacheprovider
            touch $out
          '';

      devShells.${system}.default = pkgs.mkShell {
        packages = [ python ];
      };
    };
}
