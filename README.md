# T3 Code Host Patching & Verification Tooling (`local/host-tooling`)

Curated snapshot of the local host scripts, patch stack, packaging helpers, systemd user units, shell environment config, and pacman hooks used to maintain and verify patched `t3code-nightly-bin` builds on Arch/CachyOS.

## Fork Branch Layout (`fs10102020/t3code`)

| Branch | Purpose |
| --- | --- |
| `main` | Clean fast-forward mirror of `pingdotgg/t3code` `main`. |
| `fix/cold-start-probe-timeouts` | Clean 5-commit atomic stack of the active local cold-start probe patches rebased onto `v0.1.18-nightly.20261222.6600` (`a382090f2ed0`): `antigravity-probe-cache`, `pi-cold-start`, `opencode-cold-start`, `relay-cold-start`, `github-cold-start`. |
| `local/patched-nightly` | Rolling ref tracking the exact deployed patched nightly build (`a382090f2ed0` + upstream PR #50250 + upstream PR #50251 + the 5 active local patches). |
| `local/host-tooling` | Orphan branch (this branch) archiving the curated host automation, patch configs, local `.patch` files, packaging helpers, systemd units, and pacman hooks. |
| `fix/provider-initial-check-retry` | Open upstream PR #50250 (kept untouched). |
| `fix/antigravity-probe-timeout-overrides` | Open upstream PR #50251 (kept untouched). |

## Folder-to-Host Path Mapping

| Repo Path | Live Host Path | Contents |
| --- | --- | --- |
| `bin/` | `~/.local/bin/` | `t3-patches`, `t3-patches-autofix`, `t3-verify` |
| `lib/t3-patches-autofix/` | `~/.local/lib/t3-patches-autofix/` | Autofix runtime (`ast_test_guard.mjs`, `backends.py`, `ledger_lib.py`, `prompts.py`) and test suites (`test_autofix.py`, `test_pipeline.py`, `test_verify.py`) |
| `pkg/t3code-local-pkg/` | `~/dev/t3code-local-pkg/` | Local `.asar` / server / desktop-main rebuild and verification helpers (`build-desktop-main.mjs`, `build-server.mjs`, `extract-build-config.mjs`, `inspect-asar-patches.mjs`, `patch-asar.mjs`, `resolve-asar.mjs`, `test-local-pkg.mjs`, `vitest-desktop-node.config.mjs`) |
| `config/t3-patches/` | `~/.config/t3-patches/` | `patches.json`, `autofix.json`, and `local/*.patch` (5 active + 2 retired patches referenced by `patches.json`) |
| `systemd/user/` | `~/.config/systemd/user/` | `t3-local-patches.{service,path}`, `t3-local-patches-pass2.service`, `t3-local-patches-reconcile.timer`, `t3-patches-autofix.service`, `t3-post-update-check.{service,path}` |
| `config/fish/functions/` | `~/.config/fish/functions/` | `t3.fish` |
| `config/fish/conf.d/` | `~/.config/fish/conf.d/` | `t3code-probes.fish` |
| `config/environment.d/` | `~/.config/environment.d/` | `50-t3code-probes.conf` |
| `system/pacman-hooks/` | `/etc/pacman.d/hooks/` | `95-t3code-local-patches.hook` |
| `system/sbin/` | `/usr/local/sbin/` | `t3-patches-pacman-hook`, `t3-patches-install-root` |

## Intentionally Excluded from This Branch

- Runtime state and caches (`~/.local/state/t3-patches/*`, `~/.cache/t3-patches-autofix/*`, `__pycache__/`)
- Generated package artifacts (`~/dev/t3code-local-pkg/PKGBUILD`, `*.pkg.tar.zst`, `*.AppImage`, `*.asar`)
- Root-only privilege rules (`/etc/sudoers.d/*`) and user application data (`~/.config/t3code-*`)
