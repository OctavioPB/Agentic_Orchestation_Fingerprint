'use client';
// Client hook: the auth cookie only exists in the browser.

import { useEffect, useState } from 'react';
import { decodeTenantId, getTokenFromCookie } from '@/lib/auth';

export interface TenantAuth {
  token: string;
  tenant: string;
}

/**
 * Reads the tenant token after mount, not during render. The server has no cookie, so
 * reading it while rendering made server and client HTML differ (hydration error).
 * `ready` is false until the cookie has been read.
 */
export function useTenantAuth(): { auth: TenantAuth | null; ready: boolean } {
  const [state, setState] = useState<{ auth: TenantAuth | null; ready: boolean }>({
    auth: null,
    ready: false,
  });
  useEffect(() => {
    const token = getTokenFromCookie();
    const tenant = token ? decodeTenantId(token) : null;
    setState({ auth: token && tenant ? { token, tenant } : null, ready: true });
  }, []);
  return state;
}
