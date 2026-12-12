import react from '@vitejs/plugin-react';
import { defineConfig, loadEnv } from 'vite';

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, '.', 'OPSAGENT_');
  const apiProxy = {
    target: env.OPSAGENT_PROXY_TARGET || 'http://127.0.0.1:8000',
    changeOrigin: true,
    rewrite: (path: string) => path.replace(/^\/api/, ''),
  };
  const proxy = { '/api/chat': apiProxy, '/api/sessions': apiProxy, '/api/projects': apiProxy, '/api/schedules': apiProxy };
  return {
    plugins: [react()],
    server: { proxy },
    preview: { proxy },
    build: {
      rollupOptions: {
        output: { manualChunks: { react: ['react', 'react-dom/client'], markdown: ['react-markdown', 'remark-gfm'] } },
      },
    },
  };
});
