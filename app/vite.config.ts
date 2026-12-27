import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import tailwindcss from '@tailwindcss/vite';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const backendUrl = process.env.ARCHIVE_DEV_BACKEND_URL || '';
const backendToken = process.env.ARCHIVE_DEV_BACKEND_TOKEN || '';

// Vite 配置：兼顾 Tauri 2 开发服务与浏览器直连并发后端代理
export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, 'src'),
    },
  },
  clearScreen: false,
  server: {
    host: '127.0.0.1',
    port: 1420,
    strictPort: true,
    proxy: backendUrl
      ? {
          '/api': {
            target: backendUrl,
            changeOrigin: false,
            headers: backendToken ? { 'X-Archive-Token': backendToken } : undefined,
          },
        }
      : undefined,
  },
  build: {
    target: 'es2022',
    outDir: 'dist',
    sourcemap: false,
    rollupOptions: {
      output: {
        manualChunks(id) {
          if (id.includes('node_modules/motion') || id.includes('node_modules/framer-motion')) return 'vendor-motion';
          if (id.includes('node_modules/@radix-ui')) return 'vendor-radix';
          if (id.includes('node_modules/lucide-react')) return 'vendor-icons';
          if (id.includes('node_modules/react') || id.includes('node_modules/scheduler') || id.includes('node_modules/zustand')) return 'vendor-react';
          return undefined;
        },
      },
    },
  },
});
