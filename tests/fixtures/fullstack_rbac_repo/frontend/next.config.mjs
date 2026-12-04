/** @type {import('next').NextConfig} */
const nextConfig = {
  async rewrites() {
    return [
      {
        source: "/edge/:path*",
        destination: "/api/v1/:path*",
      },
    ];
  },
};

export default nextConfig;
