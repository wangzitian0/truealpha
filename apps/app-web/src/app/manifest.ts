import type { MetadataRoute } from "next";

export default function manifest(): MetadataRoute.Manifest {
  return {
    name: "TrueAlpha",
    short_name: "TrueAlpha",
    description: "Personal fundamental & supply-chain investment research",
    start_url: "/research",
    display: "standalone",
    background_color: "#06080f",
    theme_color: "#06080f",
    orientation: "portrait-primary",
    icons: [
      {
        src: "/icon.svg",
        sizes: "any",
        type: "image/svg+xml",
        purpose: "any",
      },
    ],
  };
}
