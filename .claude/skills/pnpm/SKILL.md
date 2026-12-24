---
name: "pnpm"
description: "Always-on dispatch rule — apply whenever installing Node.js dependencies: use pnpm, not npm or yarn, unless the project pins a different package manager"
---

# Node.js dependencies: use pnpm

- Install Node dependencies with `pnpm` (`pnpm install`,
  `pnpm add <pkg>`), not `npm` or `yarn`. Agent users share one
  machine-wide pnpm store, so every package is stored once and
  hard-linked into each project's `node_modules` — npm would
  duplicate the dependency tree on disk per checkout.
- Exception: when the project pins a different package manager —
  `packageManager` in `package.json` or an existing
  `package-lock.json` / `yarn.lock` / `bun.lock` — respect the
  declared tool and its lockfile. Do not migrate the project as part
  of your task.
- Never edit the pnpm store directory by hand; manage it only through
  `pnpm` commands.
