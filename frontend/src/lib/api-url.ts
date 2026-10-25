/** Where the browser reaches the API. */
export const API_URL = process.env.NEXT_PUBLIC_API_URL ?? "http://localhost:8090";

/** Where the Next.js server reaches the API: inside Docker that is the compose service, not localhost. */
export const INTERNAL_API_URL = process.env.API_INTERNAL_URL ?? API_URL;
