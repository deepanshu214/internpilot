import { cookies } from "next/headers";
import { COOKIE, authEnabled, safeEqual, sessionToken } from "./auth";

/** Verify session cookie in Server Actions and API routes (defense-in-depth alongside middleware). */
export async function isAuthed(): Promise<boolean> {
  if (!authEnabled()) {
    return process.env.NODE_ENV !== "production" || Boolean(process.env.ALLOW_NO_AUTH);
  }
  const cookie = (await cookies()).get(COOKIE)?.value ?? "";
  return Boolean(cookie) && safeEqual(cookie, await sessionToken());
}

export async function requireAuth(): Promise<void> {
  if (!(await isAuthed())) throw new Error("Unauthorized");
}
