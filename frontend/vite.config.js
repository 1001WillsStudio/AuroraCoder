import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import http from 'node:http'

const frontendPort  = parseInt(process.env.VITE_PORT            || '3000')
const backendPort   = parseInt(process.env.VITE_BACKEND_PORT    || '8080')
const gatewayPort   = parseInt(process.env.VITE_GATEWAY_PORT    || '8081')

// Dedicated HTTP agent per proxy target — prevents SSE long-poll connections
// from starving short-lived REST requests sharing the same socket pool.
const gatewayAgent = new http.Agent({ keepAlive: true, maxSockets: 20 })
const backendAgent = new http.Agent({ keepAlive: true, maxSockets: 10 })

export default defineConfig({
  plugins: [react()],
  server: {
    port: frontendPort,
    proxy: {
      // Only the backend owns these two endpoints. The gateway owns all
      // other desktop API routes, including auth, Goals and history.
      '^/api/(health|reload)([?]|$)': {
        target: `http://localhost:${backendPort}`,
        changeOrigin: true,
        agent: backendAgent,
      },
      '/health': {
        target: `http://localhost:${gatewayPort}`,
        changeOrigin: true,
        agent: gatewayAgent,
      },
      '/api': {
        target: `http://localhost:${gatewayPort}`,
        changeOrigin: true,
        agent: gatewayAgent,
        configure: (proxy) => {
          proxy.on('proxyRes', (response) => {
            if (response.headers['content-type']?.startsWith('text/event-stream')) {
              response.headers['x-accel-buffering'] = 'no'
              response.headers['cache-control'] = 'no-cache'
            }
          })
        },
      },
    }
  },
  build: {
    outDir: 'dist',
    sourcemap: true
  }
})
