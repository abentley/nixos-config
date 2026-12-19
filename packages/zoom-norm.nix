# Provide a Nix package for zoom-norm.
{
  pkgs ? import <nixpkgs> { },
}:

let
  script = pkgs.writers.writePython3 "zoom-norm.py" { } (
    pkgs.lib.removePrefix "#!/usr/bin/env python3\n" (builtins.readFile ../scripts/zoom-norm.py)
  );
in
pkgs.writeShellApplication {
  name = "zoom-norm";
  runtimeInputs = [
    pkgs.ffmpeg
    pkgs.wavpack
  ];
  text = ''
    exec ${script} "$@"
  '';
}
