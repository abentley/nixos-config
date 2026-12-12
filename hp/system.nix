# Provide a NixOS system configuration for the hp machine.
{
  self,
  nixpkgs,
  home-manager,
  ...
}:
let
  custom = (
    { config, pkgs, ... }:
    let
      # Compensate for 4:3 resolution (1024x768) stretched onto a 16:9 panel.
      squashedTerminus = pkgs.runCommand "terminus-bold-squashed.ttf" {
        nativeBuildInputs = [ pkgs.fontforge ];
      } ''
        fontforge -lang=py -c '
import fontforge, psMat
f = fontforge.open("${pkgs.terminus_font_ttf}/share/fonts/truetype/TerminusTTF-Bold.ttf")
f.selection.all()
f.transform(psMat.scale(0.75, 1.0))
f.generate("'"$out"'")
'
      '';
    in
    {
      networking.hostName = "hp"; # Define your hostname.
      # Enable features
      myFeatures = {
        grub = {
          bootMode = "bios";
          resolution = "1024x768";
          useTerminus = true;
          font = squashedTerminus;
          splashImage = pkgs.fetchurl {
            url = "https://assets.aaronbentley.com/treemoon-3.png";
            sha256 = "4d7b02f8e950f8bf5e9b45cf993d8307ad3778980d131e1d8d4cf09aa9fdfd16";
          };
        };
        homeManager.enable = true;
        flakeSupport.enable = true;
      };
    }
  );
in
nixpkgs.lib.nixosSystem {
  system = "x86_64-linux";
  modules = [
    ../physical-machine.nix
    ./hardware-configuration.nix
    ../suites/base.nix
    ../suites/laptop.nix
    ../features/options.nix # Add the new options file
    home-manager.nixosModules.home-manager
    custom
  ];
}
