/**
 * Web app login. The backend gates every /api route behind a session cookie
 * (see backend/auth.py); these calls bypass the ApiClient wrapper because a 401
 * from /auth/login means "wrong password", not "session expired".
 */

const AUTH_BASE = '/api/auth';

/** Fired whenever an API call comes back 401; AuthGate answers with the login screen. */
export const AUTH_REQUIRED_EVENT = 'auth:required';

export function notifyIfUnauthorized(response: Response): void {
  if (response.status === 401) {
    window.dispatchEvent(new Event(AUTH_REQUIRED_EVENT));
  }
}

export interface SessionState {
  authenticated: boolean;
  auth_enabled: boolean;
}

export async function getSession(): Promise<SessionState> {
  try {
    const response = await fetch(`${AUTH_BASE}/session`);
    if (response.ok) return response.json();
  } catch {
    // Network failure: fall through to the login screen, which reports it on submit.
  }
  return { authenticated: false, auth_enabled: true };
}

export type LoginResult = 'ok' | 'wrong_password' | 'rate_limited' | 'unavailable';

export async function login(password: string): Promise<LoginResult> {
  try {
    const response = await fetch(`${AUTH_BASE}/login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password }),
    });
    if (response.ok) return 'ok';
    if (response.status === 401) return 'wrong_password';
    if (response.status === 429) return 'rate_limited';
    return 'unavailable';
  } catch {
    return 'unavailable';
  }
}

export async function logout(): Promise<void> {
  await fetch(`${AUTH_BASE}/logout`, { method: 'POST' }).catch(() => undefined);
}
