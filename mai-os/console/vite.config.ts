import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

// The console talks to the MAI-OS API: in dev, forward /api and /ws to it.
const API = process.env.MAIOS_API ?? 'http://localhost:8000'

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      '/api': API,
      '/health': API,
      '/ws': { target: API, ws: true },
    },
  },
})
