import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

export default defineConfig({
  plugins: [vue()],
  server: {
    proxy: {
      '/v1': { target: process.env.API_PROXY || 'http://127.0.0.1:8000' },
    },
  },
})
