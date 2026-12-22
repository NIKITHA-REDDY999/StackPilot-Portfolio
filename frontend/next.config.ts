import type { NextConfig } from "next";

const FASTAPI_ORIGIN = process.env.STACKPILOT_API_ORIGIN ?? "http://127.0.0.1:8000";
const verificationDir = process.env.STACKPILOT_VERIFY_BUILD_DIR;
if (verificationDir && !/^\.next-verify-[a-f0-9]{32}$/.test(verificationDir)) {
  throw new Error("STACKPILOT_VERIFY_BUILD_DIR must be a dedicated .next-verify- directory with a UUID suffix.");
}
const distDir = verificationDir ?? (process.env.STACKPILOT_LAUNCHER === "1" ? ".next-stackpilot" : undefined);

const nextConfig: NextConfig = {
  devIndicators: false,
  ...(distDir ? { distDir } : {}),
  /**
   * Proxy all /api/v1/* requests to the FastAPI backend.
   *
   * Architecture D2: the browser never holds a second origin.
   * The session cookie stays first-party (SameSite=Lax works correctly).
   * FastAPI itself binds to 127.0.0.1 — the UI is the only public listener.
   */
  async rewrites() {
    return [
      {
        source: "/api/v1/:path*",
        destination: `${FASTAPI_ORIGIN}/api/v1/:path*`,
      },
    ];
  },

  // Keep turbopack off for stability during Phase 1 development.
  // Enable when it reaches stable.
};

export default nextConfig;
