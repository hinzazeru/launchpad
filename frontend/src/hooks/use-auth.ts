import { createContext, useContext } from 'react';

interface AuthContextValue {
  /** False when the backend runs without APP_PASSWORD (local dev); hides logout. */
  authEnabled: boolean;
  logout: () => Promise<void>;
}

export const AuthContext = createContext<AuthContextValue>({
  authEnabled: false,
  logout: async () => undefined,
});

export function useAuth(): AuthContextValue {
  return useContext(AuthContext);
}
