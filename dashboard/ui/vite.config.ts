import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
declare const process: {env: {FOREX_AI_RELEASE_ID?: string}};
export default defineConfig({
  plugins:[react()],
  base:"/",
  define:{__FOREX_AI_RELEASE_ID__:JSON.stringify(process.env.FOREX_AI_RELEASE_ID || "")},
  build:{target:"es2022",outDir:"dist",assetsDir:"assets",sourcemap:false,cssCodeSplit:false},
  server:{host:"127.0.0.1",port:5173,strictPort:true,
    proxy:{"/api":{target:"http://127.0.0.1:8765",changeOrigin:true}}},
});
