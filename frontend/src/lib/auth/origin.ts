/**
 * The address the browser uses for this app. `request.url` is not it: the standalone server builds
 * that from the interface it listens on, so in the production image (HOSTNAME=0.0.0.0) it is
 * `http://0.0.0.0:3000`. The gateway's origin allowlist refuses that, and a redirect to it goes nowhere.
 *
 * APP_URL wins when set, for a reverse proxy that does not pass the original Host header on.
 */
export function requestOrigin(request: Request): string {
  const configured = process.env.APP_URL;
  if (configured) return new URL(configured).origin;

  const url = new URL(request.url);
  const host = request.headers.get("host") ?? url.host;
  const forwarded = request.headers.get("x-forwarded-proto")?.split(",")[0].trim();
  const protocol = forwarded === "https" || forwarded === "http" ? forwarded : url.protocol.replace(":", "");
  return `${protocol}://${host}`;
}
