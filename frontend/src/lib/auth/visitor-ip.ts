/**
 * The visitor's address, from the X-Forwarded-For entry added by our own reverse proxy.
 *
 * TRUSTED_PROXY_COUNT is how many proxies we run in front of this app. Each one adds the address it
 * saw to the end of the list; everything before that came from the visitor and can be made up. So
 * with no proxy (the default) nothing here can be trusted, and null is returned: believing it would
 * let anyone get a fresh sign-in allowance, for guessing passwords, by changing a header.
 */
export function visitorIp(forwardedFor: string | null, trustedProxies = trustedProxyCount()): string | null {
  if (trustedProxies < 1 || !forwardedFor) return null;
  const addresses = forwardedFor.split(",").map((address) => address.trim());
  const address = addresses[addresses.length - trustedProxies];
  return address && /^[0-9a-fA-F.:]+$/.test(address) ? address : null;
}

export function trustedProxyCount(): number {
  const count = Number(process.env.TRUSTED_PROXY_COUNT ?? 0);
  return Number.isInteger(count) && count > 0 ? count : 0;
}
