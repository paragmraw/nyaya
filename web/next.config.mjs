/** @type {import('next').NextConfig} */
const nextConfig = {
  // Static HTML/CSS/JS export; no Node server at runtime.
  // The Python MCP container serves the built `out/` via Starlette StaticFiles.
  output: "export",

  // Image optimization requires a Node server; for static export we use the
  // Image component with unoptimized: true to still get proper sizing/CLS prevention
  // without the optimization API. Images are served as-is from the public/ folder.
  images: {
    unoptimized: true,
  },

  // Disable source maps in production to avoid leaking source code structure.
  productionBrowserSourceMaps: false,

  // App Router pages are statically generated at build time. Live data is
  // fetched client-side against the same-origin REST endpoints.
  trailingSlash: true,

  // Dev-only rewrites so the SPA can proxy /api/*, /mcp, and /preview/* to the
  // local uvicorn server during `npm run dev`. Next strips rewrites from the
  // `output: 'export'` production build (a benign warning is emitted), so
  // this only affects local dev.
  async rewrites() {
    return [
      { source: "/api/:path*", destination: "http://localhost:8000/api/:path*" },
      { source: "/mcp", destination: "http://localhost:8000/mcp" },
      { source: "/preview/:path*", destination: "http://localhost:8000/preview/:path*" },
    ];
  },
};

export default nextConfig;