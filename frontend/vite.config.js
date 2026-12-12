import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// https://vite.dev/config/
export default defineConfig({
  plugins: [react()],
  build: {
    rolldownOptions: {
      output: {
        codeSplitting: {
          groups: [
            {
              name: "vendor-react",
              test: /node_modules[\\/](react|react-dom|react-router|react-router-dom|scheduler)[\\/]/,
              priority: 20,
            },
            {
              name: "vendor-sentry",
              test: /node_modules[\\/]@sentry[\\/]/,
              priority: 15,
            },
            {
              name: "vendor-http",
              test: /node_modules[\\/]axios[\\/]/,
              priority: 10,
            },
          ],
        },
      },
    },
  },
});
