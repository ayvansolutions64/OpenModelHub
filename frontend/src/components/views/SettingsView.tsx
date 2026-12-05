import { useCallback, useEffect, useState } from 'react'
import {
  fetchRuntimeSettings,
  logoutAuthSessions,
  rotateOwnerToken,
  saveRuntimeSettings,
  testRuntimeSettings,
} from '../../services/api'
import type {
  DestinationClass,
  RuntimeConfigSource,
  RuntimeSettingsResponse,
  RuntimeSettingsTestResponse,
  RuntimeStatus,
  SupportedRuntime,
} from '../../types'
import { formatRuntimeName } from '../../utils/runtime'

export type SettingsViewProps = {
  runtimeStatus?: RuntimeStatus
  onSettingsSaved?: () => void
  onLogout?: () => Promise<{ ok: boolean; error?: string }>
  onRotationComplete?: () => void
}

function getDestinationLabel(destinationClass: DestinationClass | null | undefined): string | null {
  switch (destinationClass) {
    case 'local':
      return 'Local Runtime'
    case 'private_network':
      return 'Local Network'
    case 'public_remote':
      return 'Remote Runtime'
    default:
      return null
  }
}

function formatTestErrorFeedback(
  res: RuntimeSettingsTestResponse,
  runtimeType: string,
): { bannerText: string; diagnosticText: string | null } {
  if (res.error_code === 'blocked_destination') {
    return {
      bannerText:
        "Connection blocked: This endpoint is restricted by OpenModelHub's runtime security policy.",
      diagnosticText:
        res.diagnostic ?? "Endpoint is restricted by OpenModelHub's runtime security policy.",
    }
  }
  if (res.error_code === 'resolution_error') {
    return {
      bannerText:
        res.diagnostic
          ? `DNS resolution failed: ${res.diagnostic}`
          : 'DNS resolution failed: Could not resolve the runtime hostname.',
      diagnosticText: res.diagnostic ?? 'Could not resolve the runtime hostname.',
    }
  }
  return {
    bannerText:
      res.diagnostic || `Connection test failed: ${formatRuntimeName(runtimeType)} is unreachable.`,
    diagnosticText: res.diagnostic,
  }
}

export function SettingsView({
  onSettingsSaved,
  onLogout,
  onRotationComplete,
}: SettingsViewProps) {
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)

  // Form input state
  const [runtimeType, setRuntimeType] = useState('ollama')
  const [baseUrl, setBaseUrl] = useState('')
  const [connectTimeout, setConnectTimeout] = useState('5.0')
  const [requestTimeout, setRequestTimeout] = useState('180.0')

  // Supported runtimes from discovery
  const [supportedRuntimes, setSupportedRuntimes] = useState<SupportedRuntime[]>([])

  // Authoritative saved baseline from backend
  const [savedSettings, setSavedSettings] = useState<RuntimeSettingsResponse | null>(null)

  // Live status & diagnostics
  const [connected, setConnected] = useState(false)
  const [latencyMs, setLatencyMs] = useState<number | null>(null)
  const [diagnostic, setDiagnostic] = useState<string | null>(null)
  const [configSource, setConfigSource] = useState<RuntimeConfigSource>('default')
  const [destinationClass, setDestinationClass] = useState<DestinationClass | null>(null)

  // Action status
  const [isTesting, setIsTesting] = useState(false)
  const [isSaving, setIsSaving] = useState(false)
  const [feedbackMessage, setFeedbackMessage] = useState<{
    type: 'success' | 'error'
    text: string
  } | null>(null)

  // Owner Backend Access controls state
  const [isLoggingOut, setIsLoggingOut] = useState(false)
  const [accessError, setAccessError] = useState<string | null>(null)
  const [showRotateForm, setShowRotateForm] = useState(false)
  const [currentTokenInput, setCurrentTokenInput] = useState('')
  const [isRotating, setIsRotating] = useState(false)
  const [rotateError, setRotateError] = useState<string | null>(null)
  const [rotationResult, setRotationResult] = useState<{
    newToken: string
    sessionsRevoked: boolean
  } | null>(null)
  const [savedAcknowledged, setSavedAcknowledged] = useState(false)
  const [copyFeedback, setCopyFeedback] = useState<string | null>(null)

  const applySettingsData = useCallback((data: RuntimeSettingsResponse) => {
    setSavedSettings(data)
    if (data.runtime_type) {
      setRuntimeType(data.runtime_type)
    }
    setBaseUrl(data.base_url)
    setConnectTimeout(String(data.connect_timeout_seconds))
    setRequestTimeout(String(data.request_timeout_seconds))
    setConnected(data.connected)
    setLatencyMs(data.latency_ms)
    setDiagnostic(data.diagnostic)
    setConfigSource(data.config_source)
    setDestinationClass(data.config_source === 'error' ? null : (data.destination_class ?? null))

    let runtimes = Array.isArray(data.supported_runtimes) ? [...data.supported_runtimes] : []
    if (runtimes.length === 0 && data.runtime_type) {
      runtimes = [{ runtime_type: data.runtime_type, default_base_url: data.base_url }]
    } else if (data.runtime_type && !runtimes.some((r) => r.runtime_type === data.runtime_type)) {
      runtimes.push({ runtime_type: data.runtime_type, default_base_url: data.base_url })
    }
    setSupportedRuntimes(runtimes)
  }, [])

  const handleRetry = useCallback(async () => {
    setLoading(true)
    setLoadError(null)
    try {
      const data = await fetchRuntimeSettings()
      applySettingsData(data)
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      setLoadError(msg)
    } finally {
      setLoading(false)
    }
  }, [applySettingsData])

  useEffect(() => {
    let cancelled = false

    async function initSettings() {
      try {
        const data = await fetchRuntimeSettings()
        if (!cancelled) {
          applySettingsData(data)
        }
      } catch (err: unknown) {
        if (!cancelled) {
          const msg = err instanceof Error ? err.message : String(err)
          setLoadError(msg)
        }
      } finally {
        if (!cancelled) {
          setLoading(false)
        }
      }
    }

    void initSettings()

    return () => {
      cancelled = true
    }
  }, [applySettingsData])

  // Dirty state calculation
  const ctFloat = parseFloat(connectTimeout)
  const rtFloat = parseFloat(requestTimeout)
  const isDirty =
    !loading &&
    savedSettings !== null &&
    (runtimeType !== savedSettings.runtime_type ||
      baseUrl.trim() !== savedSettings.base_url ||
      (!isNaN(ctFloat) && ctFloat !== savedSettings.connect_timeout_seconds) ||
      (!isNaN(rtFloat) && rtFloat !== savedSettings.request_timeout_seconds))

  function handleRuntimeTypeChange(newRuntimeType: string) {
    if (newRuntimeType === runtimeType) return

    const prevDefault = supportedRuntimes.find((r) => r.runtime_type === runtimeType)?.default_base_url
    const newDefault = supportedRuntimes.find((r) => r.runtime_type === newRuntimeType)?.default_base_url

    if (newDefault && (!baseUrl.trim() || baseUrl.trim() === prevDefault)) {
      setBaseUrl(newDefault)
    }

    setRuntimeType(newRuntimeType)
    setDestinationClass(null)
    setFeedbackMessage(null)
  }

  function handleBaseUrlChange(nextUrl: string) {
    if (nextUrl !== baseUrl) {
      setDestinationClass(null)
    }
    setBaseUrl(nextUrl)
    setFeedbackMessage(null)
  }

  function handleRevert() {
    if (!savedSettings) return
    setRuntimeType(savedSettings.runtime_type)
    setBaseUrl(savedSettings.base_url)
    setConnectTimeout(String(savedSettings.connect_timeout_seconds))
    setRequestTimeout(String(savedSettings.request_timeout_seconds))
    setDestinationClass(
      savedSettings.config_source === 'error' ? null : (savedSettings.destination_class ?? null),
    )
    setFeedbackMessage(null)
  }

  async function handleTest() {
    if (isTesting || isSaving) return
    setIsTesting(true)
    setFeedbackMessage(null)

    const ct = parseFloat(connectTimeout)
    const rt = parseFloat(requestTimeout)

    try {
      const res = await testRuntimeSettings({
        runtime_type: runtimeType,
        base_url: baseUrl.trim(),
        connect_timeout_seconds: isNaN(ct) ? 5.0 : ct,
        request_timeout_seconds: isNaN(rt) ? 180.0 : rt,
      })

      setConnected(res.connected)
      setLatencyMs(res.latency_ms)
      setDestinationClass(res.destination_class ?? null)
      if (res.normalized_base_url) {
        setBaseUrl(res.normalized_base_url)
      }

      if (res.connected) {
        setDiagnostic(res.diagnostic)
        setFeedbackMessage({ type: 'success', text: 'Connection test passed.' })
      } else {
        const formatted = formatTestErrorFeedback(res, runtimeType)
        setDiagnostic(formatted.diagnosticText)
        setFeedbackMessage({
          type: 'error',
          text: formatted.bannerText,
        })
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      setConnected(false)
      setLatencyMs(null)
      setDestinationClass(null)
      setDiagnostic(msg)
      setFeedbackMessage({ type: 'error', text: msg })
    } finally {
      setIsTesting(false)
    }
  }

  async function handleSave() {
    if (!isDirty || isSaving || isTesting) return
    setIsSaving(true)
    setFeedbackMessage(null)

    const ct = parseFloat(connectTimeout)
    const rt = parseFloat(requestTimeout)

    if (isNaN(ct) || ct < 0.1 || ct > 60.0) {
      setFeedbackMessage({
        type: 'error',
        text: 'Connect timeout must be a number between 0.1 and 60.0 seconds.',
      })
      setIsSaving(false)
      return
    }

    if (isNaN(rt) || rt < 1.0 || rt > 600.0) {
      setFeedbackMessage({
        type: 'error',
        text: 'Request timeout must be a number between 1.0 and 600.0 seconds.',
      })
      setIsSaving(false)
      return
    }

    try {
      const res = await saveRuntimeSettings({
        runtime_type: runtimeType,
        base_url: baseUrl.trim(),
        connect_timeout_seconds: ct,
        request_timeout_seconds: rt,
      })

      setSavedSettings(res)
      setRuntimeType(res.runtime_type)
      setBaseUrl(res.base_url)
      setConnectTimeout(String(res.connect_timeout_seconds))
      setRequestTimeout(String(res.request_timeout_seconds))
      setConnected(res.connected)
      setLatencyMs(res.latency_ms)
      setDiagnostic(res.diagnostic)
      setConfigSource(res.config_source)
      setDestinationClass(res.config_source === 'error' ? null : (res.destination_class ?? null))
      if (Array.isArray(res.supported_runtimes) && res.supported_runtimes.length > 0) {
        setSupportedRuntimes(res.supported_runtimes)
      }
      setFeedbackMessage({
        type: 'success',
        text: 'Configuration saved and active.',
      })

      if (onSettingsSaved) {
        onSettingsSaved()
      }
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      setFeedbackMessage({ type: 'error', text: msg })
      setConnected(false)
      setDestinationClass(null)
      setDiagnostic(msg)
    } finally {
      setIsSaving(false)
    }
  }

  async function handleLogoutClick() {
    if (isLoggingOut || isRotating || rotationResult !== null) return
    setIsLoggingOut(true)
    setAccessError(null)
    try {
      if (onLogout) {
        const res = await onLogout()
        if (!res.ok && res.error) {
          setAccessError(res.error)
        }
      } else {
        await logoutAuthSessions()
      }
    } catch (err: unknown) {
      setAccessError(
        err instanceof Error ? err.message : 'Unable to sign out right now.',
      )
    } finally {
      setIsLoggingOut(false)
    }
  }

  async function handleConfirmRotate() {
    const trimmed = currentTokenInput.trim()
    if (isRotating || !trimmed) {
      if (!trimmed) {
        setRotateError('Enter your current owner access token to confirm rotation.')
      }
      return
    }

    setIsRotating(true)
    setRotateError(null)
    setCopyFeedback(null)

    try {
      const res = await rotateOwnerToken(trimmed)
      setCurrentTokenInput('')
      if (!res.rotated || !res.new_token) {
        setRotateError('Token rotation did not return a confirmed new owner token.')
        return
      }
      setShowRotateForm(false)
      setSavedAcknowledged(false)
      setRotationResult({
        newToken: res.new_token,
        sessionsRevoked: res.sessions_revoked,
      })
    } catch (err: unknown) {
      const msg =
        err instanceof Error ? err.message : 'Owner token rotation failed.'
      setRotateError(msg)
    } finally {
      setIsRotating(false)
    }
  }

  async function handleCopyNewToken() {
    if (!rotationResult?.newToken) return
    try {
      if (typeof navigator !== 'undefined' && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(rotationResult.newToken)
        setCopyFeedback('Copied')
      } else {
        setCopyFeedback('Clipboard unavailable — copy the token manually.')
      }
    } catch {
      setCopyFeedback('Copy failed — copy the token manually.')
    }
  }

  function handleFinishRotation() {
    if (!savedAcknowledged) return
    setRotationResult(null)
    setSavedAcknowledged(false)
    setCopyFeedback(null)
    onRotationComplete?.()
  }

  const currentDefaultUrl =
    supportedRuntimes.find((r) => r.runtime_type === runtimeType)?.default_base_url ||
    'http://127.0.0.1:11434'
  const destinationBadgeLabel = getDestinationLabel(destinationClass)
  const showUnencryptedRemoteWarning =
    destinationClass === 'public_remote' && baseUrl.trim().toLowerCase().startsWith('http://')
  const runtimeControlsLockedByRotation = rotationResult !== null

  return (
    <section className="subpage">
      <div className="page-heading">
        <div>
          <span className="section-kicker">CONFIGURATION</span>
          <h2>Settings</h2>
          <p>Configure how OpenModelHub connects to model inference runtimes and system resources.</p>
        </div>
      </div>

      {loading && (
        <div className="settings-loading-card" data-testid="settings-loading">
          <div className="spinner"></div>
          <p>Loading runtime settings...</p>
        </div>
      )}

      {loadError && (
        <div className="settings-alert-banner alert-error" role="alert" data-testid="settings-load-error">
          <span className="alert-icon">⚠</span>
          <div className="alert-body">
            <h4>Unable to load runtime configuration</h4>
            <p>{loadError}</p>
            <button type="button" className="secondary-button" onClick={() => void handleRetry()}>
              Retry
            </button>
          </div>
        </div>
      )}

      {!loading && !loadError && (
        <>
          {feedbackMessage && (
            <div
              className={`settings-feedback-banner ${
                feedbackMessage.type === 'success' ? 'feedback-success' : 'feedback-error'
              }`}
              role={feedbackMessage.type === 'error' ? 'alert' : 'status'}
              data-testid={`settings-${feedbackMessage.type}-banner`}
            >
              <span className="feedback-icon">
                {feedbackMessage.type === 'success' ? '✓' : '⚠'}
              </span>
              <span>{feedbackMessage.text}</span>
            </div>
          )}

          {configSource === 'error' && (
            <div
              className="settings-alert-banner alert-warning"
              role="alert"
              data-testid="settings-degraded-banner"
            >
              <div className="alert-content">
                <h4>Degraded Configuration Mode</h4>
                <p>
                  The saved configuration file could not be parsed. The system is operating in degraded mode using default fallback settings. Saving a valid configuration below will restore normal operation.
                </p>
              </div>
            </div>
          )}

          <div className="settings-section-card" data-testid="runtime-settings-card">
            <div className="settings-card-header">
              <div className="settings-header-title">
                <div className="settings-icon">◉</div>
                <div>
                  <h3>Model Runtime</h3>
                  <p>Configure the local or network {formatRuntimeName(runtimeType)} inference endpoint.</p>
                </div>
              </div>
              <div className="settings-header-badges">
                <span
                  className={`settings-badge config-badge-${configSource}`}
                  data-testid="config-source-badge"
                >
                  {configSource.toUpperCase()} CONFIG
                </span>
                <span
                  className={`settings-badge status-badge ${
                    connected ? 'status-connected' : 'status-disconnected'
                  }`}
                  data-testid="connection-status-badge"
                >
                  <span className="status-dot"></span>
                  {connected ? (
                    <>
                      CONNECTED{' '}
                      {latencyMs !== null && (
                        <span className="latency-text">· {latencyMs} ms</span>
                      )}
                    </>
                  ) : (
                    'NOT CONNECTED'
                  )}
                </span>
                {isDirty && (
                  <span className="settings-badge unsaved-badge" data-testid="unsaved-badge">
                    UNSAVED CHANGES
                  </span>
                )}
              </div>
            </div>

            {diagnostic && (
              <div className="settings-diagnostic-box" data-testid="settings-diagnostic-box">
                <span className="diagnostic-label">DIAGNOSTIC</span>
                <p className="diagnostic-text">{diagnostic}</p>
              </div>
            )}

            <form
              className="settings-form"
              onSubmit={(e) => {
                e.preventDefault()
                void handleSave()
              }}
            >
              <div className="settings-form-grid">
                <div className="settings-field">
                  <label htmlFor="settings-runtime-type">Runtime Type</label>
                  <select
                    id="settings-runtime-type"
                    name="runtime_type"
                    value={runtimeType}
                    onChange={(e) => handleRuntimeTypeChange(e.target.value)}
                    disabled={isSaving || isTesting}
                    className="settings-input"
                    data-testid="select-runtime-type"
                  >
                    {supportedRuntimes.map((r) => (
                      <option key={r.runtime_type} value={r.runtime_type}>
                        {formatRuntimeName(r.runtime_type)}
                      </option>
                    ))}
                  </select>
                  <span className="field-hint">Select the active model inference runtime.</span>
                </div>

                <div className="settings-field settings-field-wide">
                  <div className="settings-field-label-row">
                    <label htmlFor="settings-base-url">{formatRuntimeName(runtimeType)} Base URL</label>
                    {destinationBadgeLabel && (
                      <span
                        className={`settings-badge destination-badge destination-badge-${destinationClass}`}
                        data-testid="destination-class-badge"
                      >
                        {destinationBadgeLabel}
                      </span>
                    )}
                  </div>
                  <input
                    id="settings-base-url"
                    name="base_url"
                    type="text"
                    value={baseUrl}
                    onInput={(e) => handleBaseUrlChange(e.currentTarget.value)}
                    onChange={(e) => handleBaseUrlChange(e.currentTarget.value)}
                    placeholder={currentDefaultUrl}
                    disabled={isSaving || isTesting}
                    className="settings-input"
                    data-testid="input-base-url"
                  />
                  {showUnencryptedRemoteWarning && (
                    <div
                      className="settings-inline-warning"
                      role="alert"
                      data-testid="unencrypted-remote-warning"
                    >
                      <span aria-hidden="true">⚠</span>
                      <span>
                        Warning: This remote runtime connection uses unencrypted HTTP. Requests and responses may be exposed in transit.
                      </span>
                    </div>
                  )}
                  <span className="field-hint">
                    Endpoint of {formatRuntimeName(runtimeType)} (e.g., {currentDefaultUrl}).
                  </span>
                </div>

                <div className="settings-field">
                  <label htmlFor="settings-connect-timeout">Connect Timeout (seconds)</label>
                  <input
                    id="settings-connect-timeout"
                    name="connect_timeout_seconds"
                    type="number"
                    step="0.5"
                    min="0.1"
                    max="60"
                    value={connectTimeout}
                    onInput={(e) => {
                      setConnectTimeout(e.currentTarget.value)
                      setFeedbackMessage(null)
                    }}
                    onChange={(e) => {
                      setConnectTimeout(e.currentTarget.value)
                      setFeedbackMessage(null)
                    }}
                    disabled={isSaving || isTesting}
                    className="settings-input"
                    data-testid="input-connect-timeout"
                  />
                  <span className="field-hint">Initial connection timeout (0.1s – 60.0s, default 5.0).</span>
                </div>

                <div className="settings-field">
                  <label htmlFor="settings-request-timeout">Request Timeout (seconds)</label>
                  <input
                    id="settings-request-timeout"
                    name="request_timeout_seconds"
                    type="number"
                    step="1"
                    min="1"
                    max="600"
                    value={requestTimeout}
                    onInput={(e) => {
                      setRequestTimeout(e.currentTarget.value)
                      setFeedbackMessage(null)
                    }}
                    onChange={(e) => {
                      setRequestTimeout(e.currentTarget.value)
                      setFeedbackMessage(null)
                    }}
                    disabled={isSaving || isTesting}
                    className="settings-input"
                    data-testid="input-request-timeout"
                  />
                  <span className="field-hint">Inference & stream timeout (1.0s – 600.0s, default 180.0).</span>
                </div>
              </div>

              <div className="settings-action-row">
                <div className="action-buttons">
                  <button
                    type="button"
                    onClick={() => void handleTest()}
                    disabled={isTesting || isSaving || runtimeControlsLockedByRotation}
                    className="secondary-button"
                    data-testid="btn-test-connection"
                  >
                    {isTesting ? 'Testing Connection...' : 'Test Connection'}
                  </button>
                  <button
                    type="submit"
                    onClick={() => void handleSave()}
                    disabled={!isDirty || isSaving || isTesting || runtimeControlsLockedByRotation}
                    className="primary-button"
                    data-testid="btn-save-settings"
                  >
                    {isSaving ? 'Saving Configuration...' : 'Save Configuration'}
                  </button>
                </div>
                {isDirty && savedSettings && (
                  <button
                    type="button"
                    onClick={handleRevert}
                    disabled={isSaving || isTesting || runtimeControlsLockedByRotation}
                    className="revert-button"
                    data-testid="btn-revert-settings"
                  >
                    Discard Changes
                  </button>
                )}
              </div>
            </form>
          </div>
        </>
      )}

      <div className="settings-section-card" data-testid="backend-access-card">
        <div className="settings-card-header">
          <div className="settings-header-title">
            <div className="settings-icon" aria-hidden="true">⚿</div>
            <div>
              <h3>Backend Access</h3>
              <p>Manage owner authentication, browser session revocation, and token rotation.</p>
            </div>
          </div>
        </div>

        {accessError && (
          <div
            className="settings-feedback-banner feedback-error"
            role="alert"
            data-testid="backend-access-error"
          >
            <span className="feedback-icon">⚠</span>
            <span>{accessError}</span>
          </div>
        )}

        <div className="backend-access-actions">
          <div className="backend-access-copy">
            <h4>Lock Workspace / Sign Out</h4>
            <p>
              Clears in-memory workspace state and revokes all active browser sessions globally across OpenModelHub.
            </p>
          </div>
          <button
            type="button"
            className="secondary-button"
            onClick={() => void handleLogoutClick()}
            disabled={isLoggingOut || isRotating || runtimeControlsLockedByRotation}
            data-testid="btn-logout"
          >
            {isLoggingOut ? 'Signing Out…' : 'Lock / Sign Out'}
          </button>
        </div>

        <div className="backend-access-divider" />

        <div className="backend-access-actions">
          <div className="backend-access-copy">
            <h4>Rotate Owner Access Token</h4>
            <p>
              Generates a new cryptographic owner token and immediately invalidates your previous token and active sessions.
            </p>
          </div>
          {!showRotateForm && !rotationResult && (
            <button
              type="button"
              className="secondary-button"
              onClick={() => {
                setShowRotateForm(true)
                setRotateError(null)
              }}
              disabled={isLoggingOut}
              data-testid="btn-start-rotate"
            >
              Rotate Owner Token
            </button>
          )}
        </div>

        {showRotateForm && !rotationResult && (
          <form
            className="rotate-confirm-form"
            onSubmit={(e) => {
              e.preventDefault()
              void handleConfirmRotate()
            }}
            data-testid="rotate-confirm-form"
            noValidate
          >
            <div className="settings-field">
              <label htmlFor="current-owner-token">Current Owner Access Token</label>
              <input
                id="current-owner-token"
                name="current_owner_token"
                type="password"
                value={currentTokenInput}
                onInput={(e) => {
                  setCurrentTokenInput(e.currentTarget.value)
                  setRotateError(null)
                }}
                onChange={(e) => {
                  setCurrentTokenInput(e.currentTarget.value)
                  setRotateError(null)
                }}
                placeholder="Enter your current owner token to authorize rotation"
                autoComplete="current-password"
                disabled={isRotating}
                className="settings-input"
                data-testid="input-current-owner-token"
              />
              <span className="field-hint">
                Requires fresh confirmation. Previous tokens and active sessions become invalid immediately upon success.
              </span>
            </div>

            {rotateError && (
              <div
                className="settings-feedback-banner feedback-error"
                role="alert"
                data-testid="rotate-error-banner"
              >
                <span className="feedback-icon">⚠</span>
                <span>{rotateError}</span>
              </div>
            )}

            <div className="action-buttons">
              <button
                type="submit"
                className="primary-button"
                disabled={isRotating}
                data-testid="btn-confirm-rotate"
              >
                {isRotating ? 'Rotating Token…' : 'Confirm & Rotate Token'}
              </button>
              <button
                type="button"
                className="revert-button"
                onClick={() => {
                  setShowRotateForm(false)
                  setCurrentTokenInput('')
                  setRotateError(null)
                }}
                disabled={isRotating}
                data-testid="btn-cancel-rotate"
              >
                Cancel
              </button>
            </div>
          </form>
        )}

        {rotationResult && (
          <div className="rotate-result-panel" role="region" aria-label="New owner access token" data-testid="rotate-result-panel">
            <h4>New Owner Access Token Generated</h4>
            <p>
              <strong>Warning:</strong> Your previous owner access token is now invalid, and active browser sessions have been revoked. Save this new token in a secure location before returning to the unlock screen.
            </p>
            <div className="rotate-token-row">
              <code className="rotate-token-value" data-testid="rotated-new-token">
                {rotationResult.newToken}
              </code>
              <button
                type="button"
                className="secondary-button"
                onClick={() => void handleCopyNewToken()}
                data-testid="btn-copy-new-token"
              >
                {copyFeedback === 'Copied' ? 'Copied' : 'Copy Token'}
              </button>
            </div>
            {copyFeedback && copyFeedback !== 'Copied' && (
              <span className="field-hint" role="status" data-testid="copy-feedback-status">
                {copyFeedback}
              </span>
            )}
            <label className="rotate-ack-label">
              <input
                type="checkbox"
                checked={savedAcknowledged}
                onChange={(e) => setSavedAcknowledged(e.currentTarget.checked)}
                data-testid="checkbox-confirm-saved"
              />
              <span>I have stored this new owner access token securely.</span>
            </label>
            <div className="action-buttons">
              <button
                type="button"
                className="primary-button"
                disabled={!savedAcknowledged}
                onClick={handleFinishRotation}
                data-testid="btn-finish-rotation"
              >
                Return to Unlock Screen
              </button>
            </div>
          </div>
        )}
      </div>

      <div className="settings-list" style={{ marginTop: '24px' }}>
        <article className="settings-row">
          <div className="settings-icon">▤</div>
          <div className="settings-copy">
            <h3>Model storage</h3>
            <p>Choose where imported and downloaded model files are stored.</p>
          </div>
          <span className="setting-status">NOT CONFIGURED</span>
        </article>

        <article className="settings-row">
          <div className="settings-icon">⌘</div>
          <div className="settings-copy">
            <h3>Hardware information</h3>
            <p>Hardware detection and model compatibility checks are planned.</p>
          </div>
          <span className="setting-status">PENDING</span>
        </article>

        <article className="settings-row">
          <div className="settings-icon">◇</div>
          <div className="settings-copy">
            <h3>Privacy</h3>
            <p>
              OpenModelHub is being designed around local-first operation.
              Network activity will be explicit when implemented.
            </p>
          </div>
          <span className="setting-status">LOCAL-FIRST</span>
        </article>
      </div>
    </section>
  )
}
