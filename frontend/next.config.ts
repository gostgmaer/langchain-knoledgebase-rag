import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // Lets the production Dockerfile (frontend/Dockerfile) copy just
  // .next/standalone + .next/static + public into the runtime image,
  // instead of shipping the full node_modules tree.
  output: "standalone",
  headers() {
    return [
      {
        source: "/:path*",
        headers: [
          // No other site may show this app in a frame and trick people into clicking it.
          { key: "Content-Security-Policy", value: "frame-ancestors 'none'" },
          { key: "X-Frame-Options", value: "DENY" },
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
          { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
        ],
      },
    ];
  },
};

export default nextConfig;
