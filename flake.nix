{
  description = "A very basic flake";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs?ref=nixos-26.11";
    home-manager.url = "github:nix-community/home-manager/release-26.11";
    home-manager.inputs.nixpkgs.follows = "nixpkgs";
    nixos-wsl.url = "github:nix-community/NixOS-WSL/main";
    old-nixpkgs.url = "github:nixos/nixpkgs?ref=nixos-24.11";
    old-nixpkgs.flake = false;
    unstable.url = "github:NixOS/nixpkgs/nixos-unstable";
    antigravity-nix = {
      url = "github:jacopone/antigravity-nix";
      inputs.nixpkgs.follows = "unstable";
    };
    lanzaboote = {
      url = "github:nix-community/lanzaboote";
      inputs.nixpkgs.follows = "nixpkgs";
    };
  };

  outputs =
    inputs@{
      self,
      nixpkgs,
      old-nixpkgs,
      home-manager,
      nixos-wsl,
      unstable,
      antigravity-nix,
      lanzaboote,
    }:
    let
      # Pass the system attribute directly to the Nixpkgs import.
      pkgs = import nixpkgs {
        system = "x86_64-linux";
        config = { };
        overlays = [ ];
      };
      # Define a list of packages in a central place
      selection =
        with pkgs;
        (import ./suites/base.nix {
          config = { };
          pkgs = pkgs;
          lib = pkgs.lib;
        }).environment.systemPackages
        ++ [
          # add other packages here
        ];
    in
    {
      # The devShell output for a temporary environment.
      devShells.x86_64-linux.default = pkgs.mkShellNoCC {
        packages = selection;
      };

      # A separate, installable package that contains all your dev tools.
      packages.x86_64-linux.default = pkgs.buildEnv {
        name = "my-dev-tools";
        paths = selection;
      };

      packages.x86_64-linux.patch-beeper = pkgs.callPackage ./packages/patch-beeper.nix { };
      packages.x86_64-linux.nvim-server = pkgs.callPackage ./packages/nvim-server.nix { };
      packages.x86_64-linux.nvim-open = pkgs.callPackage ./packages/nvim-open.nix { };
      packages.x86_64-linux.zoom-norm = pkgs.callPackage ./packages/zoom-norm.nix { };

      nixosConfigurations.lappy = import ./lappy/system.nix inputs;
      nixosConfigurations.thinky = import ./thinky/system.nix inputs;
      nixosConfigurations.thinky-wsl = import ./thinky-wsl/system.nix inputs;
      nixosConfigurations.teeny = import ./teeny/system.nix inputs;
      nixosConfigurations.gamey = import ./gamey/system.nix inputs;
      nixosConfigurations.gamey-wsl = import ./gamey-wsl/system.nix inputs;
      nixosConfigurations.hp = import ./hp/system.nix inputs;
      nixosConfigurations.skinny = import ./skinny/system.nix inputs;
      nixosConfigurations.handy = import ./handy/system.nix inputs;
      nixosConfigurations.portable = import ./portable/system.nix inputs;
    };
}
