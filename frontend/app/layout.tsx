import type { Metadata } from "next";
import "./globals.css";
import "@fontsource-variable/geist";
import "./studio.css";
import "./dashboard/workspace.css";

export const metadata: Metadata = {
  title: "StackPilot",
  description: "Local deployment platform — analyze, plan, and deploy your applications safely.",
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
