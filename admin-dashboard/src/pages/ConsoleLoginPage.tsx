import { useEffect, useState } from "react";
import { Navigate, useNavigate } from "react-router-dom";
import { api, errorDetail } from "../api/client";
import { IconEye, IconEyeOff } from "../components/icons";
import { useAuthStore } from "../store/authStore";
import "../styles/console.css";

/**
 * The operator console's own sign-in, at a route nothing public links to. Customers log in at /login,
 * which refuses operator accounts with the same answer as a wrong password; a customer who lands here
 * is told where to go, since their own password already proved who they are.
 *
 * Deliberately unlike the customer pages: a terminal, so it is obvious at a glance which door this is.
 */
const BOOT = ["zehnbot console", "link secure", "awaiting operator"];

export default function ConsoleLoginPage() {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [shown, setShown] = useState(false);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [line, setLine] = useState("");
  const signedIn = useAuthStore((s) => !!s.token && s.kind === "operator");
  const setToken = useAuthStore((s) => s.setToken);
  const navigate = useNavigate();

  // The status line types itself out, then holds on the last message
  useEffect(() => {
    if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
      setLine(BOOT[BOOT.length - 1]);
      return;
    }
    let step = 0, at = 0;
    const timer = setInterval(() => {
      const text = BOOT[step];
      at += 1;
      setLine(text.slice(0, at));
      if (at >= text.length) {
        if (step === BOOT.length - 1) return clearInterval(timer);
        step += 1;
        at = 0;
      }
    }, 55);
    return () => clearInterval(timer);
  }, []);

  if (signedIn) return <Navigate to="/overview" replace />;

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    setLoading(true);
    setError("");
    try {
      const res = await api.post("/auth/login", { email, password, console: true });
      setToken(res.data.access_token, "operator");
      navigate("/overview");
    } catch (err: unknown) {
      const response = (err as { response?: { status?: number; headers?: Record<string, string> } })?.response;
      if (response?.headers?.["x-auth-reason"] === "wrong-door") {
        setError("That is a customer account. Customers sign in at /login.");
      } else {
        setError(response?.status === 401 ? "Those details do not match." : errorDetail(err, "Could not sign in. Try again."));
      }
    } finally {
      setLoading(false);
    }
  }

  return (
    <div className="cn">
      <div className="cn-box">
        <div className="cn-bar">
          <span className="cn-dot" aria-hidden="true" />
          <span>operator console</span>
          <span className="cn-bar-right" aria-hidden="true">zehnbot</span>
        </div>
        <div className="cn-body">
          <h1 className="cn-title">Restricted access</h1>
          <p className="cn-sub" aria-live="polite">{line}<span className="cn-caret" aria-hidden="true">&nbsp;</span></p>

          <form onSubmit={handleSubmit}>
            <div className="cn-field">
              <label className="cn-label" htmlFor="console-email">Operator</label>
              <input id="console-email" className="cn-input" type="text" value={email} onChange={(e) => setEmail(e.target.value)}
                required autoComplete="username" autoCapitalize="none" spellCheck={false} placeholder="username"
                aria-invalid={!!error || undefined} />
            </div>
            <div className="cn-field">
              <label className="cn-label" htmlFor="console-password">Passphrase</label>
              <div className="cn-password">
                <input id="console-password" className="cn-input" type={shown ? "text" : "password"} value={password}
                  onChange={(e) => setPassword(e.target.value)} required autoComplete="current-password"
                  placeholder="••••••••" aria-invalid={!!error || undefined}
                  aria-describedby={error ? "console-error" : undefined} />
                <button type="button" onClick={() => setShown((s) => !s)} aria-pressed={shown}
                  aria-label={shown ? "Hide passphrase" : "Show passphrase"}>
                  {shown ? <IconEyeOff size={16} /> : <IconEye size={16} />}
                </button>
              </div>
            </div>

            {error && <p id="console-error" className="cn-error" role="alert">{error}</p>}

            <button type="submit" className="cn-btn" disabled={loading}>{loading ? "Authenticating…" : "Authenticate"}</button>
          </form>

          <p className="cn-foot">This page is monitored. Customers: bot.zehnox.com/login</p>
        </div>
      </div>
    </div>
  );
}
