"use client";

import { useEffect, useMemo, useRef, useState, useSyncExternalStore, type ChangeEvent, type ClipboardEvent, type FormEvent, type KeyboardEvent } from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useSWRConfig } from "swr";
import { ArrowRight, BarChart3, Eye, EyeOff, LockKeyhole, ShieldCheck } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { SESSION_KEY, useDataset, useSession } from "@/components/providers";
import { safeNextPath } from "@/lib/session-check";

type AuthMode = "login" | "register";
type RecoveryMode = "forgot" | "reset" | "verify" | null;

/**
 * Reading the clock is isolated here so component render bodies stay pure for
 * the React lint rules; every call site is an event handler or timer.
 */
function currentTimeMs(): number {
  return Date.now();
}

/**
 * Sign-in has to survive a sleeping free backend. This budget is larger than the
 * proxy's own 30 s login budget, so a timeout here means "the gateway never
 * answered" rather than racing the proxy's structured error.
 */
const AUTH_REQUEST_TIMEOUT_MS = 35_000;

/**
 * Verify and resend get their own budget and their own wording. A cold Render
 * instance can hold the request for tens of seconds, and "that code could not be
 * verified" would wrongly suggest the code itself was wrong.
 */
const OTP_REQUEST_TIMEOUT_MS = 45_000;

/** POST to an OTP endpoint under a bounded budget, with a truthful failure. */
async function postOtp(path: string, body: unknown, timeoutMessage: string): Promise<Response> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), OTP_REQUEST_TIMEOUT_MS);
  try {
    return await fetch(`/api/retailmind/auth/${path}`, {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify(body),
      signal: controller.signal,
    });
  } catch (reason) {
    const timedOut = reason instanceof DOMException && reason.name === "AbortError";
    throw new Error(
      timedOut
        ? timeoutMessage
        : "The analytics server could not be reached. Check your connection, then try again.",
    );
  } finally {
    clearTimeout(timer);
  }
}

/** FastAPI reports validation problems as `detail: [{ msg }]`; never show that raw. */
function apiErrorMessage(payload: unknown, fallback: string): string {
  const detail = (payload as { detail?: unknown } | null)?.detail;
  if (typeof detail === "string" && detail.trim()) return detail;
  if (Array.isArray(detail) && typeof (detail[0] as { msg?: unknown } | null)?.msg === "string") {
    return (detail[0] as { msg: string }).msg;
  }
  return fallback;
}

/**
 * Post-sign-in destination from `?next=`, restricted to a same-origin absolute
 * path. Resolved at the moment of navigation so the static login page keeps its
 * server-rendered markup and no state has to be synchronised after mount.
 */
function requestedDestination(fallback: string): string {
  if (typeof window === "undefined") return fallback;
  return safeNextPath(new URLSearchParams(window.location.search).get("next")) ?? fallback;
}

type RecoveryLink = { mode: RecoveryMode; token: string };

/**
 * Parse `?action=…&token=…` from a query string only. Taking the string (rather
 * than reading `window`) keeps this usable during server rendering.
 */
function recoveryFromSearch(search: string): RecoveryLink | null {
  const params = new URLSearchParams(search);
  const token = params.get("token") || "";
  if (!token) return null;
  const action = params.get("action");
  return { mode: action === "password-reset" ? "reset" : action === "email-verification" ? "verify" : null, token };
}

/**
 * The query string as an external store. React renders the server snapshot first
 * (so hydration matches the prerendered form) and then re-renders with the real
 * query string, which is why an email link must not be read with `useState`.
 */
function subscribeToLocation(onChange: () => void): () => void {
  window.addEventListener("popstate", onChange);
  return () => window.removeEventListener("popstate", onChange);
}

const EMPTY_SEARCH = "";

export function LoginPage({ redirectTo }: { redirectTo: string }) {
  const router = useRouter();
  const { mutate } = useSWRConfig();
  const { session, sessionError } = useSession();
  const { resetDatasetSelection } = useDataset();
  const [mode, setMode] = useState<AuthMode>("login");
  const [fullName, setFullName] = useState("");
  const [email, setEmail] = useState("");
  const [phone, setPhone] = useState("");
  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  // The sign-in page is statically prerendered, so the server HTML cannot know
  // about a `?token=` recovery link. The query string is read through an external
  // store instead: React uses the empty server snapshot for the hydration render
  // and switches to the real value immediately afterwards, so the server HTML and
  // the client agree and no hydration mismatch is logged. `recovery` holds a user
  // choice ("forgot password", "back to sign in", "done") and, while undefined,
  // the link is followed.
  const search = useSyncExternalStore(subscribeToLocation, () => window.location.search, () => EMPTY_SEARCH);
  const linkRecovery = useMemo(() => recoveryFromSearch(search), [search]);
  const [recovery, setRecovery] = useState<RecoveryLink | null | undefined>(undefined);
  const activeRecovery = recovery === undefined ? linkRecovery : recovery;
  const recoveryMode = activeRecovery?.mode ?? null;
  const recoveryToken = activeRecovery?.token ?? "";
  const [notice, setNotice] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  // Two-step registration: no account or session exists until the emailed code
  // is verified server-side.
  const [registerStep, setRegisterStep] = useState<"form" | "verify">("form");
  const [pendingEmail, setPendingEmail] = useState("");
  const [otpDigits, setOtpDigits] = useState<string[]>(["", "", "", "", "", ""]);
  const [otpExpiresAt, setOtpExpiresAt] = useState(0);
  const [resendAvailableAt, setResendAvailableAt] = useState(0);
  const [clock, setClock] = useState(0);
  const [verifying, setVerifying] = useState(false);
  const [resending, setResending] = useState(false);
  const otpInputs = useRef<Array<HTMLInputElement | null>>([]);

  useEffect(() => {
    if (registerStep !== "verify") return;
    // `clock` is seeded by the submit/resend handler that enters this step, so
    // the effect only ticks it forward.
    const timer = window.setInterval(() => setClock(currentTimeMs()), 1000);
    return () => window.clearInterval(timer);
  }, [registerStep]);

  const otpCode = otpDigits.join("");
  const otpSecondsLeft = otpExpiresAt > 0 ? Math.max(0, Math.ceil((otpExpiresAt - clock) / 1000)) : 0;
  const resendSecondsLeft = resendAvailableAt > 0 ? Math.max(0, Math.ceil((resendAvailableAt - clock) / 1000)) : 0;

  function fillOtp(raw: string) {
    const digits = raw.replace(/\D/g, "").slice(0, 6);
    setOtpDigits([0, 1, 2, 3, 4, 5].map((index) => digits[index] ?? ""));
    if (digits) window.setTimeout(() => otpInputs.current[Math.min(digits.length, 5)]?.focus(), 0);
  }

  function changeOtp(index: number, event: ChangeEvent<HTMLInputElement>) {
    const digits = event.target.value.replace(/\D/g, "");
    if (digits.length > 1) { fillOtp(digits); return; }
    setOtpDigits((current) => current.map((value, position) => (position === index ? digits.slice(0, 1) : value)));
    if (digits && index < 5) otpInputs.current[index + 1]?.focus();
  }

  function pasteOtp(event: ClipboardEvent<HTMLInputElement>) {
    const pasted = event.clipboardData.getData("text");
    if (!pasted.replace(/\D/g, "")) return;
    event.preventDefault();
    fillOtp(pasted);
  }

  function otpKeyDown(index: number, event: KeyboardEvent<HTMLInputElement>) {
    if (event.key === "Backspace" && !otpDigits[index] && index > 0) otpInputs.current[index - 1]?.focus();
    if (event.key === "Enter" && otpCode.length === 6) event.currentTarget.form?.requestSubmit();
  }

  useEffect(() => {
    if (session && !sessionError) router.replace(requestedDestination(redirectTo));
  }, [redirectTo, router, session, sessionError]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (submitting) return;
    setSubmitting(true);
    setError("");
    try {
      if (recoveryMode === "reset" && password !== confirmPassword) throw new Error("Passwords do not match.");
      const endpoint = recoveryMode === "forgot" ? "password-reset/request" : recoveryMode === "reset" ? "password-reset/confirm" : recoveryMode === "verify" ? "email-verification/confirm" : mode === "login" ? "login" : "register";
      const body = recoveryMode === "forgot" ? { email: email.trim() }
        : recoveryMode === "reset" ? { token: recoveryToken, new_password: password }
        : recoveryMode === "verify" ? { token: recoveryToken }
        : mode === "login" ? { email: email.trim(), password }
        : { full_name: fullName.trim(), email: email.trim(), phone: phone.trim() || null, password };
      // A cold Render instance needs time to boot, but the submission must never
      // be retried automatically: a timed-out POST may already have created a
      // session, so the user is asked to reload and check instead.
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), AUTH_REQUEST_TIMEOUT_MS);
      let response: Response;
      try {
        response = await fetch(`/api/retailmind/auth/${endpoint}`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify(body),
          signal: controller.signal,
        });
      } catch (reason) {
        const timedOut = reason instanceof DOMException && reason.name === "AbortError";
        throw new Error(
          timedOut
            ? "The analytics server is still starting up. Sign-in was not confirmed — reload this page, then try again."
            : "The analytics server could not be reached. Check your connection, then try again.",
        );
      } finally {
        clearTimeout(timer);
      }
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        // 502/503/504 here means the gateway gave up on a sleeping backend, not
        // that the credentials were wrong.
        if (response.status === 502 || response.status === 503 || response.status === 504) {
          throw new Error(payload.detail || "The analytics server is starting up. Wait a moment, then press Sign in again.");
        }
        throw new Error(apiErrorMessage(payload, "Authentication could not be completed."));
      }
      if (recoveryMode) {
        setNotice(payload.message || "Request completed.");
        if (recoveryMode === "reset" || recoveryMode === "verify") { setRecovery({ mode: null, token: "" }); setPassword(""); setConfirmPassword(""); }
      } else if (mode === "register") {
        // Registration only started: no account and no session yet.
        setPendingEmail(email.trim());
        setOtpDigits(["", "", "", "", "", ""]);
        setOtpExpiresAt(currentTimeMs() + Number(payload.expires_in_seconds || 300) * 1000);
        setResendAvailableAt(currentTimeMs() + Number(payload.resend_after_seconds || 60) * 1000);
        setClock(currentTimeMs());
        setNotice(payload.message || "Check your email for a six-digit code.");
        setPassword("");
        setConfirmPassword("");
        setRegisterStep("verify");
      } else {
        resetDatasetSelection();
        // Seed the session cache with the payload login already returned, so the
        // protected route does not issue a second session request.
        await mutate(SESSION_KEY, payload, { revalidate: false });
        router.replace(requestedDestination(redirectTo));
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "Authentication could not be completed.");
    } finally {
      setSubmitting(false);
    }
  }

  async function verifyOtp(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (verifying) return;
    if (!/^\d{6}$/.test(otpCode)) { setError("Enter the six-digit code from your email."); return; }
    setVerifying(true);
    setError("");
    try {
      const response = await postOtp(
        "register/verify",
        { email: pendingEmail, otp: otpCode },
        "The analytics server is still starting up. Reload this page to see whether your code was accepted.",
      );
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorMessage(payload, "That code could not be verified."));
      resetDatasetSelection();
      await mutate(SESSION_KEY, payload, { revalidate: false });
      router.replace(requestedDestination(redirectTo));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "That code could not be verified.");
      setOtpDigits(["", "", "", "", "", ""]);
      otpInputs.current[0]?.focus();
    } finally {
      setVerifying(false);
    }
  }

  async function resendOtp() {
    if (resending || resendSecondsLeft > 0) return;
    setResending(true);
    setError("");
    setNotice("");
    try {
      const response = await postOtp(
        "register/resend",
        { email: pendingEmail },
        "The analytics server is still starting up. Reload this page and check your inbox before requesting another code.",
      );
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(apiErrorMessage(payload, "A new code could not be sent."));
      setOtpDigits(["", "", "", "", "", ""]);
      setOtpExpiresAt(currentTimeMs() + Number(payload.expires_in_seconds || 300) * 1000);
      setResendAvailableAt(currentTimeMs() + Number(payload.resend_after_seconds || 60) * 1000);
      setClock(currentTimeMs());
      setNotice(payload.message || "A new code is on its way.");
      otpInputs.current[0]?.focus();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "A new code could not be sent.");
    } finally {
      setResending(false);
    }
  }

  function changeEmail() {
    setRegisterStep("form");
    setError("");
    setNotice("");
    setOtpDigits(["", "", "", "", "", ""]);
  }

  const isRecovery = recoveryMode !== null;
  const title = recoveryMode === "forgot" ? "Reset your password" : recoveryMode === "reset" ? "Choose a new password" : recoveryMode === "verify" ? "Confirm your email" : mode === "login" ? "Welcome back" : "Create your account";
  const subtitle = recoveryMode === "forgot" ? "Enter your work email and we will send a secure reset link if an account exists." : recoveryMode === "reset" ? "Use a strong password of at least 12 characters." : recoveryMode === "verify" ? "Confirm your email address to complete account setup." : mode === "login" ? "Sign in to continue to your business overview." : "Use your work email to create a private workspace.";

  function guardComposition(event: KeyboardEvent<HTMLFormElement>) {
    if (event.key === "Enter" && (event.nativeEvent.isComposing || event.keyCode === 229)) event.preventDefault();
  }

  return (
    <main className="login-page">
      <section className="login-story" aria-label="RetailMind AI product overview">
        <Link className="login-brand" href="/login" aria-label="RetailMind AI sign in">
          <span className="brand-mark"><BarChart3 aria-hidden="true" /></span>
          <span className="brand-name">RetailMind<span>AI</span></span>
        </Link>
        <div className="login-story-copy">
          <Badge variant="outline" className="login-story-badge">Business intelligence, in focus</Badge>
          <h1>Turn business data into your next clear decision.</h1>
          <p>One calm workspace for sales, customers, inventory, and the questions that move your business forward.</p>
        </div>
        <div className="login-visual" aria-hidden="true">
          <div className="visual-topline"><span>Retail performance</span><span className="visual-period">LIVE DATA</span></div>
          <div className="visual-bars"><span /><span /><span /><span /><span /><span /><span /><span /><span /><span /><span /><span /></div>
          <div className="visual-bottomline"><span><i /> Sales trend</span><span><i /> Profit trend</span></div>
        </div>
        <div className="login-story-footer"><span>Private by design</span><span>Built for informed decisions</span></div>
      </section>

      <section className="login-panel" aria-label="Sign in to RetailMind AI">
        <div className="login-card-wrap">
          <div className="login-mobile-brand">
            <span className="brand-mark"><BarChart3 aria-hidden="true" /></span>
            <span className="brand-name">RetailMind<span>AI</span></span>
          </div>
          <Card className="login-card">
            <CardContent>
              {registerStep === "verify" ? (
                <div className="otp-step">
                  <div className="login-heading">
                    <span className="login-heading-icon"><LockKeyhole aria-hidden="true" /></span>
                    <p className="eyebrow">One last step</p>
                    <h2>Check your email</h2>
                    <p>We sent a six-digit code to <strong>{pendingEmail}</strong>. Enter it below to finish creating your account.</p>
                  </div>
                  <form className="login-form" onSubmit={verifyOtp}>
                    <div className="otp-inputs" role="group" aria-label="Six-digit verification code">
                      {otpDigits.map((digit, index) => (
                        <input
                          key={index}
                          id={`otp-${index}`}
                          ref={(node) => { otpInputs.current[index] = node; }}
                          className="otp-input"
                          value={digit}
                          onChange={(event) => changeOtp(index, event)}
                          onPaste={pasteOtp}
                          onKeyDown={(event) => otpKeyDown(index, event)}
                          inputMode="numeric"
                          autoComplete={index === 0 ? "one-time-code" : "off"}
                          maxLength={1}
                          pattern="[0-9]*"
                          aria-label={`Digit ${index + 1} of 6`}
                          disabled={verifying}
                        />
                      ))}
                    </div>
                    <p className="otp-meta" aria-live="polite">
                      {otpSecondsLeft > 0
                        ? `Code expires in ${Math.floor(otpSecondsLeft / 60)}:${String(otpSecondsLeft % 60).padStart(2, "0")}`
                        : "This code has expired. Request a new one."}
                    </p>
                    {error ? <p className="login-error" role="alert">{error}</p> : null}
                    {notice ? <p className="login-notice" role="status">{notice}</p> : null}
                    <Button className="login-submit" type="submit" disabled={verifying || otpCode.length !== 6}>
                      {verifying ? "Verifying…" : "Verify and create account"}
                      {!verifying ? <ArrowRight data-icon="inline-end" aria-hidden="true" /> : null}
                    </Button>
                  </form>
                  <div className="otp-actions">
                    <button className="forgot-password-link" type="button" onClick={resendOtp} disabled={resending || resendSecondsLeft > 0}>
                      {resending ? "Sending a new code…" : resendSecondsLeft > 0 ? `Resend code in ${resendSecondsLeft}s` : "Resend code"}
                    </button>
                    <button className="forgot-password-link" type="button" onClick={changeEmail} disabled={verifying}>Use a different email</button>
                  </div>
                </div>
              ) : (
              <>
              <div className="login-heading">
                <span className="login-heading-icon"><LockKeyhole aria-hidden="true" /></span>
                <p className="eyebrow">Your analytics workspace</p>
                <h2>{title}</h2>
                <p>{subtitle}</p>
              </div>

              {!isRecovery ? <div className="login-mode-toggle" role="group" aria-label="Account access">
                <button type="button" aria-pressed={mode === "login"} onClick={() => { setMode("login"); setError(""); setNotice(""); setRegisterStep("form"); }}>Sign in</button>
                <button type="button" aria-pressed={mode === "register"} onClick={() => { setMode("register"); setError(""); setNotice(""); setRegisterStep("form"); }}>Create account</button>
              </div> : null}

              <form className="login-form" onSubmit={submit} onKeyDown={guardComposition}>
                {mode === "register" && !isRecovery ? <div className="login-field"><label htmlFor="full-name">Full name</label><Input id="full-name" autoComplete="name" value={fullName} onChange={(event) => setFullName(event.target.value)} maxLength={150} required /></div> : null}
                {recoveryMode !== "reset" && recoveryMode !== "verify" ? <div className="login-field"><label htmlFor="email">Work email</label><Input id="email" type="email" autoComplete="email" value={email} onChange={(event) => setEmail(event.target.value)} maxLength={254} required /></div> : null}
                {mode === "register" && !isRecovery ? <div className="login-field"><label htmlFor="phone">Phone <span>(optional)</span></label><Input id="phone" type="tel" autoComplete="tel" value={phone} onChange={(event) => setPhone(event.target.value)} maxLength={40} /></div> : null}
                {recoveryMode !== "forgot" && recoveryMode !== "verify" ? <div className="login-field"><label htmlFor="password">Password {(mode === "register" || recoveryMode === "reset") ? <span>(12 characters minimum)</span> : null}</label><span className="password-input-wrap"><Input id="password" type={showPassword ? "text" : "password"} autoComplete={mode === "login" ? "current-password" : "new-password"} value={password} onChange={(event) => setPassword(event.target.value)} minLength={(mode === "register" || recoveryMode === "reset") ? 12 : 1} maxLength={1024} required /><button className="password-visibility" type="button" onClick={() => setShowPassword((shown) => !shown)} aria-label={showPassword ? "Hide password" : "Show password"} aria-pressed={showPassword}>{showPassword ? <EyeOff aria-hidden="true" /> : <Eye aria-hidden="true" />}</button></span></div> : null}
                {recoveryMode === "reset" ? <div className="login-field"><label htmlFor="confirm-password">Confirm new password</label><Input id="confirm-password" type={showPassword ? "text" : "password"} autoComplete="new-password" value={confirmPassword} onChange={(event) => setConfirmPassword(event.target.value)} minLength={12} maxLength={1024} required /></div> : null}
                {mode === "login" && !isRecovery ? <div className="login-assistance"><button className="forgot-password-link" type="button" onClick={() => { setRecovery({ mode: "forgot", token: "" }); setError(""); setNotice(""); }}>Forgot password?</button></div> : null}
                {error ? <p className="login-error" role="alert">{error}</p> : null}
                {notice ? <p className="login-notice" role="status">{notice}</p> : null}
                {/* A slow or sleeping backend must never block signing in. */}
                <Button className="login-submit" type="submit" disabled={submitting}>
                  {submitting ? "Please wait…" : recoveryMode === "forgot" ? "Send reset link" : recoveryMode === "reset" ? "Update password" : recoveryMode === "verify" ? "Confirm email" : mode === "login" ? "Sign in to workspace" : "Create account"}
                  {!submitting ? <ArrowRight data-icon="inline-end" aria-hidden="true" /> : null}
                </Button>
              </form>

              {isRecovery ? <button className="forgot-password-link login-return" type="button" onClick={() => { setRecovery({ mode: null, token: "" }); setError(""); setNotice(""); }}>Back to sign in</button> : null}

              </>
              )}
              <div className="login-assurance"><ShieldCheck aria-hidden="true" /><span>Passwords are hashed and sessions are verified by the existing MySQL-backed account service.</span></div>
              <p className="login-access-note">Owner access is assigned separately by your workspace administrator.</p>
            </CardContent>
          </Card>
          <p className="login-footer">RetailMind AI · Intelligent Universal Business Analytics Platform</p>
        </div>
      </section>
    </main>
  );
}
