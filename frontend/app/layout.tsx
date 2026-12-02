import type { Metadata, Viewport } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "GOAT Trade AI",
  description: "Intelligent market trading assistant with mandatory human approval",
  manifest: "/manifest.webmanifest",
};

export const viewport: Viewport = { themeColor: "#030605", width: "device-width", initialScale: 1 };

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body className="min-h-screen">{children}</body>
    </html>
  );
}
