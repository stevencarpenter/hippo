{
  description = "hippo — local knowledge capture daemon (Rust daemon only; the Python brain stays on uv)";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-26.05-darwin";
  };

  outputs =
    { self, nixpkgs }:
    let
      systems = [
        "aarch64-darwin"
        "x86_64-darwin"
      ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});

      src =
        let
          keep = [
            "Cargo.toml"
            "Cargo.lock"
            "crates"
            "config"
            "launchd"
          ];
        in
        nixpkgs.lib.cleanSourceWith {
          src = ./.;
          filter =
            path: _type:
            let
              rel = nixpkgs.lib.removePrefix (toString ./. + "/") (toString path);
              head = builtins.head (nixpkgs.lib.splitString "/" rel);
            in
            builtins.elem head keep;
        };

      version = (builtins.fromTOML (builtins.readFile ./Cargo.toml)).workspace.package.version;
    in
    {
      packages = forAllSystems (pkgs: rec {
        default = hippo-daemon;

        hippo-daemon = pkgs.rustPlatform.buildRustPackage {
          pname = "hippo-daemon";
          inherit version src;

          cargoLock.lockFile = ./Cargo.lock;

          cargoBuildFlags = [
            "-p"
            "hippo-daemon"
            "--bin"
            "hippo"
          ];
          buildNoDefaultFeatures = true;

          # build.rs derives the version from `git describe`, which cannot run
          # in the nix sandbox. State it instead, matching what a build from a
          # release tag produces, so `hippo doctor` sees the CLI, daemon, and
          # brain agree. A build from an untagged commit therefore reports the
          # workspace version rather than a commit-distance string.
          HIPPO_VERSION_FULL = version;

          nativeBuildInputs = [ pkgs.pkg-config ];
          buildInputs = [
            pkgs.libiconv
            # reqwest uses native-tls, which is Security.framework on darwin.
            pkgs.apple-sdk
          ];

          doCheck = false;

          meta = {
            description = "Local knowledge capture daemon for macOS";
            homepage = "https://github.com/stevencarpenter/hippo";
            mainProgram = "hippo";
            platforms = systems;
          };
        };

        hippo-daemon-otel = hippo-daemon.overrideAttrs (old: {
          pname = "${old.pname}-otel";
          buildNoDefaultFeatures = false;
        });
      });

      apps = forAllSystems (pkgs: {
        default = {
          type = "app";
          program = "${self.packages.${pkgs.stdenv.hostPlatform.system}.hippo-daemon}/bin/hippo";
        };
      });

      formatter = forAllSystems (pkgs: pkgs.nixfmt-tree);
    };
}
