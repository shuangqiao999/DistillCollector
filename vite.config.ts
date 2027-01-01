import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// 开发模式：Vite 代理 /api 与 /health 到本地后端（127.0.0.1:8710）。
// 生产模式：后端同源承载 dist/（见 backend/app/api/__init__.py _mount_static），
// 前端一律相对路径，无 CORS、无端口硬编码（对齐 Memora v0.17.5 决策）。
export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": "http://127.0.0.1:8710",
      "/health": "http://127.0.0.1:8710",
    },
  },
  build: {
    outDir: "dist",
  },
});