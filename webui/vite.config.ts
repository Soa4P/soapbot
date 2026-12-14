import { fileURLToPath, URL } from 'node:url'

import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

/**
 * The bundle is written straight into the Python package.
 *
 * Serving it from a second location would mean the wheel and the UI could be at
 * different versions — the classic "the panel shows a field the API removed" bug.
 * Emitting into `src/soapbot/webui/dist` puts both on one build artifact and one
 * version number.
 */
export default defineConfig({
  plugins: [vue()],
  resolve: {
    alias: { '@': fileURLToPath(new URL('./src', import.meta.url)) },
  },
  build: {
    outDir: '../src/soapbot/webui/dist',
    emptyOutDir: true,
    // Sourcemaps in an admin panel hand a casual attacker a map of every endpoint and
    // comment. They cost nothing to omit on a bundle that ships to operators.
    sourcemap: false,
    chunkSizeWarningLimit: 700,
    rollupOptions: {
      output: {
        // The views are already lazy chunks (`router/index.ts` imports each by string),
        // but nothing separated the framework from them, so every view chunk carried
        // its own copy of the runtime's import graph and a panel release invalidated
        // the lot. Grouping vue/router/pinia means a release re-downloads only the
        // views that changed.
        // A function rather than the object form: Rollup's types narrowed the object
        // form to "one chunk per listed module" and no longer accept the group form,
        // while the behaviour we want is exactly "everything vue-ish into `vendor`".
        manualChunks(id: string) {
          if (/node_modules[\/](vue|vue-router|pinia|@vue)[\/]/.test(id)) return 'vendor'
          return undefined
        },
      },
    },
  },
  server: {
    // Explicit rather than "whatever Vite's default happens to be": the dev server
    // evaluates modules and serves files from disk, so it must never be reachable from
    // another host. A `--host` flag on the command line can still override this, which
    // is why the test asserts the dev script does not pass one.
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      // Dev only: the FastAPI origin. Keeping the proxy means the client can use
      // relative URLs in both dev and production, so there is no environment-specific
      // base URL to get wrong at deploy time.
      '/api': {
        target: 'http://127.0.0.1:6185',
        changeOrigin: false,
      },
    },
  },
  preview: {
    // Preview is a separate server with its own file-serving path (CVE-2025-58752 /
    // CVE-2026-39365): pin it to loopback too instead of relying on inheritance.
    host: '127.0.0.1',
  },
})
