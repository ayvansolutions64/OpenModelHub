import { useState, type FormEvent } from 'react'
import type { AuthPhase } from '../../types'

export interface UnlockViewProps {
  phase: AuthPhase
  authError: string | null
  sessionNotice: string | null
  serviceUnavailable: boolean
  onUnlock: (token: string) => Promise<boolean>
  onRetryStatus: () => Promise<void>
}

export function UnlockView({
  phase,
  authError,
  sessionNotice,
  serviceUnavailable,
  onUnlock,
  onRetryStatus,
}: UnlockViewProps) {
  const [tokenInput, setTokenInput] = useState('')
  const [showSetupHelp, setShowSetupHelp] = useState(false)

  const isChecking = phase === 'checking'
  const isAuthenticating = phase === 'authenticating'
  const isUnavailableError = phase === 'error'

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (isChecking || isAuthenticating) return

    const candidate = tokenInput
    const succeeded = await onUnlock(candidate)
    if (succeeded) {
      setTokenInput('')
    }
  }

  return (
    <main className="unlock-shell" data-testid="unlock-screen">
      <section className="unlock-card" aria-labelledby="unlock-heading">
        <div className="unlock-brand">
          <div className="brand-mark" aria-hidden="true">
            <span />
            <span />
            <span />
          </div>
          <div className="brand-copy">
            <h1>OpenModelHub</h1>
            <span>LOCAL-FIRST AI WORKSPACE</span>
          </div>
        </div>

        <div className="unlock-header">
          <span className="section-kicker">OWNER ACCESS REQUIRED</span>
          <h2 id="unlock-heading">
            {isChecking
              ? 'Verifying workspace session…'
              : isUnavailableError
                ? 'Backend connection required'
                : 'Unlock OpenModelHub'}
          </h2>
          <p className="unlock-subtitle">
            {isChecking
              ? 'Checking whether your browser holds an active owner session.'
              : isUnavailableError
                ? 'OpenModelHub could not verify authentication status with the local backend.'
                : 'Owner authentication is required before accessing models, conversations, or runtime settings.'}
          </p>
        </div>

        {isChecking && (
          <div className="unlock-status-box" role="status" data-testid="auth-checking-state">
            <div className="spinner" aria-hidden="true" />
            <span>Connecting to local authentication service…</span>
          </div>
        )}

        {!isChecking && sessionNotice && (
          <div
            className="unlock-banner unlock-notice"
            role="status"
            data-testid="unlock-session-notice"
          >
            {sessionNotice}
          </div>
        )}

        {!isChecking && authError && (
          <div
            className="unlock-banner unlock-error"
            role="alert"
            data-testid="unlock-error-banner"
          >
            <strong>
              {serviceUnavailable
                ? 'Backend authentication unavailable'
                : isUnavailableError
                  ? 'Security check blocked'
                  : 'Authentication failed'}
            </strong>
            <p>{authError}</p>
          </div>
        )}

        {isUnavailableError ? (
          <div className="unlock-retry-panel" data-testid="auth-unavailable-panel">
            <button
              type="button"
              className="primary-button unlock-submit"
              onClick={() => void onRetryStatus()}
              data-testid="btn-retry-auth-check"
            >
              Retry Connection
            </button>
          </div>
        ) : (
          !isChecking && (
            <form
              className="unlock-form"
              onSubmit={(e) => void handleSubmit(e)}
              noValidate
            >
              <div className="settings-field">
                <label htmlFor="owner-access-token">Owner Access Token</label>
                <input
                  id="owner-access-token"
                  name="owner_token"
                  type="password"
                  value={tokenInput}
                  onInput={(e) => setTokenInput(e.currentTarget.value)}
                  onChange={(e) => setTokenInput(e.currentTarget.value)}
                  placeholder="Paste the locally generated owner token"
                  autoComplete="current-password"
                  autoFocus
                  disabled={isAuthenticating}
                  className="settings-input unlock-token-input"
                  data-testid="input-owner-token"
                  aria-describedby="owner-token-hint"
                />
                <span id="owner-token-hint" className="field-hint">
                  Validated locally via POST /api/auth/session. Never stored in browser storage or URLs.
                </span>
              </div>

              <button
                type="submit"
                className="primary-button unlock-submit"
                disabled={isAuthenticating}
                data-testid="btn-unlock"
              >
                {isAuthenticating ? 'Unlocking…' : 'Unlock'}
              </button>
            </form>
          )
        )}

        {!isChecking && (
          <div className="unlock-help-section">
            <button
              type="button"
              className="unlock-help-toggle"
              aria-expanded={showSetupHelp}
              onClick={() => setShowSetupHelp((v) => !v)}
              data-testid="btn-toggle-first-launch-help"
            >
              {showSetupHelp ? 'Hide first-launch & token instructions' : 'First launch or need your owner token?'}
            </button>

            {showSetupHelp && (
              <div className="unlock-help-card" data-testid="first-launch-guide">
                <h3>First-launch owner access sequence</h3>
                <ol>
                  <li>
                    Start the local OpenModelHub backend. On first run, it generates a cryptographic owner token once and writes a restricted recovery file.
                  </li>
                  <li>
                    From a local terminal running as the same OS user, inspect the restricted owner token file in the backend data directory:
                    <code>Get-Content backend\data\.owner_token</code> (PowerShell) or <code>cat backend/data/.owner_token</code>.
                  </li>
                  <li>
                    Paste that token above to establish an HttpOnly session cookie for this origin.
                  </li>
                  <li>
                    You can rotate the owner token later under <strong>Settings → Backend Access</strong>.
                  </li>
                </ol>
              </div>
            )}
          </div>
        )}
      </section>
    </main>
  )
}