# CLAUDE

Project-specific guidance for AI coding agents.

## Frontend (mai-os/console)

- **Do not use Astryx** (`@astryxdesign/*`, `astryx` CLI) in this project. The user decided against it; the console is a custom futuristic HUD.
- Stack: Vite, React, TypeScript, three.js. Styling is plain CSS in `src/hud.css` (design tokens as CSS variables on `:root`); components in `src/hud.tsx`, 3D in `src/Scene3D.tsx`.
- Visual direction: swarm-sim style holographic HUD (see `swarm-sim/index.html`): abyssal dark blue, cyan accent, one identity colour per vehicle, glass panels with cut corners, glow. Status colours: cyan = ok, amber = degraded, red = lost.
- The console must work offline: bundle fonts and libraries, no CDN.
- Weapon, targeting or engagement features are out of scope.
