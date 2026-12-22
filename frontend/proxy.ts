import { NextRequest, NextResponse } from "next/server";

export function proxy(request: NextRequest) {
  const configured = process.env.STACKPILOT_PUBLIC_ORIGIN;
  if (!configured) return NextResponse.next();
  const origin = new URL(configured);
  const host = request.headers.get("host");
  if (host !== origin.host && host !== `127.0.0.1:${origin.port}`) {
    return new NextResponse("Invalid local host.", { status: 400 });
  }
  if (process.env.STACKPILOT_BOOT_ID && ["/login", "/setup"].includes(request.nextUrl.pathname)) {
    return NextResponse.redirect(new URL("/", configured));
  }
  if (request.nextUrl.pathname === "/__stackpilot_ready" && process.env.STACKPILOT_MONITOR_ID) {
    return NextResponse.json({ launch_id: process.env.STACKPILOT_MONITOR_ID }, {
      headers: { "Cache-Control": "no-store" },
    });
  }
  return NextResponse.next();
}

export const config = { matcher: "/:path*" };
