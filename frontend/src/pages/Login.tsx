import { useState } from 'react';
import { Loader2, Lock } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card';
import { Input } from '@/components/ui/input';
import { login, type LoginResult } from '@/services/auth';

const MESSAGES: Record<Exclude<LoginResult, 'ok'>, string> = {
  wrong_password: 'Incorrect password.',
  rate_limited: 'Too many attempts. Wait a minute and try again.',
  unavailable: "Can't sign in right now. The server may be unreachable or not configured.",
};

export function Login({ onLoggedIn }: { onLoggedIn: () => void }) {
  const [password, setPassword] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!password || submitting) return;
    setSubmitting(true);
    setError(null);
    const result = await login(password);
    setSubmitting(false);
    if (result === 'ok') {
      onLoggedIn();
    } else {
      setError(MESSAGES[result]);
      setPassword('');
    }
  };

  return (
    <div className="min-h-screen bg-background flex items-center justify-center px-4">
      <Card className="w-full max-w-sm">
        <CardHeader className="text-center">
          <CardTitle className="text-2xl">LaunchPad 💸</CardTitle>
          <CardDescription>Enter your password to continue</CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={handleSubmit} className="space-y-4">
            {/* Gives password managers a stable account to save the password against. */}
            <input type="text" name="username" autoComplete="username" value="launchpad" readOnly hidden />
            <Input
              type="password"
              name="password"
              autoComplete="current-password"
              placeholder="Password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoFocus
              aria-invalid={error !== null}
              aria-describedby={error ? 'login-error' : undefined}
            />
            {error && (
              <p id="login-error" role="alert" className="text-sm text-destructive">
                {error}
              </p>
            )}
            <Button type="submit" className="w-full" disabled={!password || submitting}>
              {submitting ? <Loader2 className="animate-spin" /> : <Lock />}
              Sign in
            </Button>
          </form>
        </CardContent>
      </Card>
    </div>
  );
}
