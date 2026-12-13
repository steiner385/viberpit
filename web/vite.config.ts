import { defineConfig, type Plugin } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import path from 'path'
import { execSync } from 'node:child_process'
import { buildManifest } from './src/pwa/manifest'

function resolveBuildSha(): string {
  if (process.env.BUILD_SHA) return process.env.BUILD_SHA
  try {
    return execSync('git rev-parse --short HEAD').toString().trim()
  } catch {
    return 'dev'
  }
}

/** Emits the web app manifest at build time from the same source the app's
 *  brand comes from. `emitFile` only runs on a real build, so
 *  `/manifest.webmanifest` is absent under `vite dev` — testing installation
 *  needs `npm run build && npm run preview`, not the dev server. */
function webManifestPlugin(): Plugin {
  const body = () => JSON.stringify(buildManifest(), null, 2)
  return {
    name: 'viberpit-web-manifest',
    apply: 'build',
    generateBundle() {
      this.emitFile({ type: 'asset', fileName: 'manifest.webmanifest', source: body() })
    },
  }
}

export default defineConfig({
  plugins: [react(), tailwindcss(), webManifestPlugin()],
  define: {
    __BUILD_SHA__: JSON.stringify(resolveBuildSha()),
  },
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  build: {
    // React (react, react-dom, scheduler — the JSX runtime included) pinned into
    // ONE named chunk. Without it, which chunk they live in depends on
    // what every lazy chunk happens to import: the ⌘F search kit (D-11) imports
    // only React, and that alone split React's JSX runtime out of the shared chunk
    // into a preloaded chunk of its own, re-imported by ~30 chunks. Measured on the
    // D-11 build: initial 300.4 → 300.2 kB gzip, entry 160.3 → 106.4 (React now
    // ships in this chunk, preloaded, instead of in the entry — `initialJs` is the
    // honest total). Only ever narrow this to modules every page needs — a group
    // pulls its modules into the initial load.
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            {
              name: 'vendor-react',
              test: /[\\/]node_modules[\\/](?:react|react-dom|scheduler)[\\/]/,
            },
            // The router, for the same reason: every page needs it, and where it lands
            // otherwise depends on the lazy chunks. When the Android share sheet joined
            // the NativeHost chunk, the router moved from its own preloaded chunk into
            // the entry (entry 148.7 → 178.7 kB gzip, initial unchanged).
            {
              name: 'vendor-router',
              test: /[\\/]node_modules[\\/]react-router(?:-dom)?[\\/]/,
            },
            // The form/overlay primitives the initial load already imports. Left to the
            // splitter they fall out as a dozen sub-kB chunks, and each costs a gzip
            // header plus a modulepreload tag; the lazy jobs list (#3758) tipped several
            // of them into separate chunks (+1.1 kB gzip initial, #3768).
            {
              name: 'ui-primitives',
              test: /[\\/]src[\\/]ui[\\/](?:Badge|Button|Dialog|Field|Input|Kbd|useFocusTrap|useOverlayState)\.tsx?$/,
            },
          ],
        },
      },
    },
  },
  server: {
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8787',
        changeOrigin: true,
      },
      // The display link's exchange page is server-rendered (#3543), not part of the bundle.
      '/kiosk': {
        target: 'http://127.0.0.1:8787',
        changeOrigin: true,
      },
      '/ws': {
        target: 'ws://127.0.0.1:8787',
        ws: true,
      },
    },
  },
})
