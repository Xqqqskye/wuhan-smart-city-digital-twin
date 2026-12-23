import { fileURLToPath, URL } from 'node:url'
import { defineConfig, loadEnv } from 'vite'
import vue from '@vitejs/plugin-vue'
import { createCityGateway } from './server/cityGateway.mjs'

// https://vite.dev/config/
export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), '')
  const backendUrl = env.TRAVEL_API_URL || 'http://127.0.0.1:8002'
  const proxy = {
    '/api/travel': backendUrl,
    '/api/agent': backendUrl,
    '/api/siting': backendUrl
  }
  const gateway = createCityGateway({ ...env, UNIFIED_AGENT_URL: backendUrl })
  return {
    plugins: [vue(), gateway.vitePlugin()],
    server: { proxy },
    preview: { proxy },
    resolve: {
      alias: {
        '@': fileURLToPath(new URL('./src', import.meta.url))
      }
    },
    build: {
      rollupOptions: {
        output: {
          manualChunks: {
            mapbox: ['mapbox-gl'],
            element: ['element-plus'],
            vendor: ['vue', 'vue-router', 'axios']
          }
        }
      }
    }
  }
})
