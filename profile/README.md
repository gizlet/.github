# Gizlet

**Open pocket Linux for handhelds.** Gizlet turns budget RK3326 handhelds (R36S, R36MAX2, G80C, R36S V20) into pocket Linux computers with a 60 FPS gamepad-first Launcher, desktop Launchers for macOS & Windows, an in-browser player, and an open, zero-tax app Store.

[Visit gizlet.io](https://gizlet.io/) · [Browse Store](https://gizlet.io/explore) · [Install Gizlet OS](https://gizlet.io/install) · [Create a Gizlet](https://gizlet.io/create) · [Blog](https://gizlet.io/blog) · [Contributing](https://github.com/gizlet/.github/blob/main/CONTRIBUTING.md) ([中文](https://github.com/gizlet/.github/blob/main/CONTRIBUTING.zh-CN.md)) · [质子 OS 中文介绍](https://github.com/gizlet/os/blob/main/README.zh-CN.md)

<p align="center">
  <img src="https://raw.githubusercontent.com/gizlet/os/main/docs/screenshots/launcher-home.png" width="48%" alt="Gizlet OS Launcher home screen">&nbsp;
  <img src="https://raw.githubusercontent.com/gizlet/rustcraft/main/store/play.png" width="48%" alt="Rustcraft 3D voxel sandbox on Gizlet OS">
  <br><sub>Gizlet OS Launcher and <a href="https://github.com/gizlet/rustcraft">Rustcraft</a></sub>
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/gizlet/overeaten/main/store/dining.png" width="48%" alt="Overeaten 3D sushi buffet game">&nbsp;
  <img src="https://raw.githubusercontent.com/gizlet/bud-office/main/store/screenshots/office.png" width="48%" alt="Bud Office pixel monitor for Codex and Claude Code">
  <br><sub><a href="https://github.com/gizlet/overeaten">Overeaten</a> and <a href="https://github.com/gizlet/bud-office">Bud Office</a></sub>
</p>

## Three-Layer Architecture

Gizlet OS separates hardware, shared runtimes, and userland software so system updates never break apps and shared engines are never duplicated across packages:

- **`rootfs`** — Read-only Linux base system, multi-board U-Boot probing, drivers, and `systemd` ([`gizlet/os`](https://github.com/gizlet/os)).
- **`runtime`** — Shared read-only SquashFS runtimes: **System Runtime 1** (`glibc`, Mesa Panfrost/PanVK, SDL2, raylib 6.0 & 6.2, GStreamer, Gizlet Sans) updated over the air with rollback, plus modular `kind = "runtime"` layers (`runtime-pm`, `runtime-frt`, `runtime-retroarch`, `runtime-ppsspp`, `runtime-flycast`, or custom language layers like `runtime-java`).
- **`game / app` & `service`** — Installable `.gzl` packages for foreground games/apps (with per-profile saves, optional background audio, and built-in local AI gateway) and `systemd`-managed background services with full-screen gamepad settings.

## Core Platform & Tools

| Project | What it does |
| --- | --- |
| [Gizlet OS](https://github.com/gizlet/os) ([中文](https://github.com/gizlet/os/blob/main/README.zh-CN.md)) | Read-only Linux base system, Runtime 1, 60 FPS handheld Launcher, and SD card images for the R36 family. |
| [Gizlet (`gizlet.io`)](https://github.com/gizlet/gizlet) | Open Store registry, web player, accounts, hosted publishing, cloud profiles, and downloads on Cloudflare Workers. |
| [Gizlet for macOS](https://github.com/gizlet/macos) & [Windows](https://github.com/gizlet/windows) | Desktop Launchers to play Store games, flash/update Gizlet OS TF cards offline, publish hosted gizlets, and manage handhelds over Wi-Fi. |
| [Gizlet Skills](https://github.com/gizlet/skill) ([中文](https://github.com/gizlet/skill/blob/main/README.zh-CN.md)) | Agent skills for scaffolding, building, optimizing, flashing cards, and publishing games and apps with an AI coding agent. |
| [rayui](https://github.com/gizlet/rayui) & [device-input](https://github.com/gizlet/device-input) | Gamepad-first UI toolkit for Rust + raylib and unified input mapping across handhelds, desktop, and web. |
| [flutter_gizlet](https://github.com/gizlet/flutter_gizlet) & [flutter-pi](https://github.com/gizlet/flutter-pi) | Build and run Flutter apps directly on DRM/KMS with GStreamer hardware video and gamepad focus navigation. |
| Shared Runtimes | Schema 3 `kind = "runtime"` SquashFS layers: [runtime-pm](https://github.com/gizlet/runtime-pm), [runtime-frt](https://github.com/gizlet/runtime-frt), [runtime-retroarch](https://github.com/gizlet/runtime-retroarch), [runtime-ppsspp](https://github.com/gizlet/runtime-ppsspp), [runtime-flycast](https://github.com/gizlet/runtime-flycast). |

## Featured Games, Apps & Services

| Project | Stack | What it does |
| --- | --- | --- |
| [Rustcraft](https://github.com/gizlet/rustcraft) | Rust + raylib | Original 3D voxel survival sandbox with infinite worlds, six biomes, and crafting. |
| [Overeaten](https://github.com/gizlet/overeaten) | Rust + raylib | 3D sushi buffet game — cross-platform reference for handheld, macOS, Windows, and browser play. |
| [The Little Prince](https://github.com/li3g/little-prince) | Rust + raylib | A 3D adventure across three tiny planets. |
| [Bud Office](https://github.com/gizlet/bud-office) | Rust + raylib | Pixel office that shows what Codex and Claude Code sessions on your computer are doing. |
| [Gizlet Live](https://github.com/gizlet/live) | Flutter | Live TV and radio player with HLS/MP3/AAC streams and background audio. |
| [Models Viewer](https://github.com/gizlet/models-viewer) | Rust + raylib | Pocket 3D gallery of 61 open CC0 / CC BY models. |
| [Browser](https://github.com/gizlet/browser) | WPE WebKit | Single-page handheld web browser with gamepad pointer and on-screen keyboard. |
| [Emulation Center](https://github.com/gizlet/emulation-center) | Rust + rayui | Installs, updates, and launches RetroArch and PPSSPP for your own ROMs. |
| [SuperTux](https://github.com/gizlet/supertux) | C++ / Bazel | Classic open-source platformer built from upstream source for handhelds. |
| [Tailscale](https://github.com/gizlet/tailscale) | Go + Rust (`service`) | Unofficial background service that joins your handheld to your tailnet, with a gamepad settings UI. |

## Build & Publish a Gizlet

Every game, app, service, or shared runtime is described by one [`gizlet.toml`](https://github.com/gizlet/gizlet/blob/main/docs/gizlet-toml.md) and packaged as a `.gzl` archive:

- **Start with an AI agent:** send your coding agent [`https://github.com/gizlet/skill`](https://github.com/gizlet/skill) to design, build, test, and publish a game or app end to end.
- **Games & apps:** build natively with **Rust + raylib / `rayui`**, **Flutter (`flutter_gizlet`)**, or **C/C++ + SDL2**, or run on top of a shared `kind = "runtime"` SquashFS layer.
- **Services & runtimes:** package background daemons with `kind = "service"` (plus a gamepad `settings` screen), or publish reusable language/engine SquashFS layers with `kind = "runtime"`. See the [Gizlet OS developer guide](https://github.com/gizlet/os#build-for-gizlet-os) for concrete examples.
- **Publish anywhere:** upload straight from your computer with a Gizlet account at [gizlet.io/create](https://gizlet.io/create) (no GitHub account required), or publish from GitHub Releases with our [shared release workflow](https://github.com/gizlet/.github#releasing-to-gizlet-store).

## Contributing

Pull requests and issues are welcome across all Gizlet open-source repositories. Because our projects run builds and reviews on local/self-hosted runners, external PRs may stay pending and are not merged directly — we screen them with our internal AI workflow, fix any issues, re-open useful contributions as internal PRs through our CI and code review pipeline with `Co-authored-by` credit, and close PRs that contain nothing useful. See our [Contributing Guide](https://github.com/gizlet/.github/blob/main/CONTRIBUTING.md) ([简体中文](https://github.com/gizlet/.github/blob/main/CONTRIBUTING.zh-CN.md)).
