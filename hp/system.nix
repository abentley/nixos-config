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
      iosevka416 = pkgs.iosevka.override {
        set = "grub";
        privateBuildPlan = {
          family = "Iosevka GRUB";
          spacing = "fixed";
          serifs = "sans";
          weights.bold = {
            shape = 700;
            menu = 700;
            css = 700;
          };
          slopes.upright = {
            angle = 0;
            shape = "upright";
            menu = "upright";
            css = "normal";
          };
          widths.normal = {
            shape = 416;
            menu = 5;
            css = "normal";
          };
        };
      };
      iosevka416Ttf = pkgs.runCommand "iosevka-416-bold.ttf" { } ''
        cp ${iosevka416}/share/fonts/truetype/*.ttf "$out"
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
          font = iosevka416Ttf;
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
    ../suites/optical-drive.nix
    ../features/options.nix # Add the new options file
    home-manager.nixosModules.home-manager
    custom
  ];
}
