import { useCallback, useEffect, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { AuthContext } from '@/hooks/use-auth';
import { Login } from '@/pages/Login';
import { AUTH_REQUIRED_EVENT, getSession, logout } from '@/services/auth';

type GateState = 'checking' | 'in' | 'out';

/**
 * Renders the app only with a valid session. Any API call that returns 401
 * (expired cookie, rotated SESSION_SECRET) sends the user back to Login.
 */
export function AuthGate({ children }: { children: React.ReactNode }) {
  const queryClient = useQueryClient();
  const [state, setState] = useState<GateState>('checking');
  const [authEnabled, setAuthEnabled] = useState(false);

  useEffect(() => {
    let cancelled = false;
    getSession().then((session) => {
      if (cancelled) return;
      setAuthEnabled(session.auth_enabled);
      setState(session.authenticated ? 'in' : 'out');
    });
    const onAuthRequired = () => setState('out');
    window.addEventListener(AUTH_REQUIRED_EVENT, onAuthRequired);
    return () => {
      cancelled = true;
      window.removeEventListener(AUTH_REQUIRED_EVENT, onAuthRequired);
    };
  }, []);

  const handleLoggedIn = useCallback(() => {
    setAuthEnabled(true);
    setState('in');
    // Queries that failed with 401 while logged out refetch with the new cookie.
    queryClient.invalidateQueries();
  }, [queryClient]);

  const handleLogout = useCallback(async () => {
    await logout();
    // Drop cached resumes and matches so nothing lingers behind the login screen.
    queryClient.clear();
    setState('out');
  }, [queryClient]);

  if (state === 'checking') return <div className="min-h-screen bg-background" />;
  if (state === 'out') return <Login onLoggedIn={handleLoggedIn} />;

  return (
    <AuthContext.Provider value={{ authEnabled, logout: handleLogout }}>
      {children}
    </AuthContext.Provider>
  );
}
