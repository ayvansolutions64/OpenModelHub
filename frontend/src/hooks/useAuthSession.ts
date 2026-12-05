import { useCallback, useEffect, useRef, useState } from 'react'
import {
  createAuthSession,
  fetchAuthStatus,
  isApiError,
  logoutAuthSessions,
  registerUnauthorizedHandler,
} from '../services/api'
import type { AuthMethod, AuthPhase } from '../types'

export interface UseAuthSessionOptions {
  onSessionCleared?: () => void
}

export interface UseAuthSessionReturn {
  phase: AuthPhase
  authMethod: AuthMethod | null
  authError: string | null
  sessionNotice: string | null
  serviceUnavailable: boolean
  authEpoch: number
  checkAuthStatus: () => Promise<void>
  unlock: (token: string) => Promise<boolean>
  logout: () => Promise<{ ok: boolean; error?: string }>
  completeRotationLock: () => void
}

export function useAuthSession(
  options: UseAuthSessionOptions = {},
): UseAuthSessionReturn {
  const { onSessionCleared } = options

  const [phase, setPhase] = useState<AuthPhase>('checking')
  const [authMethod, setAuthMethod] = useState<AuthMethod | null>(null)
  const [authError, setAuthError] = useState<string | null>(null)
  const [sessionNotice, setSessionNotice] = useState<string | null>(null)
  const [serviceUnavailable, setServiceUnavailable] = useState(false)
  const [authEpoch, setAuthEpoch] = useState(0)

  const phaseRef = useRef<AuthPhase>(phase)
  const onSessionClearedRef = useRef(onSessionCleared)
  const statusAbortRef = useRef<AbortController | null>(null)

  useEffect(() => {
    phaseRef.current = phase
  }, [phase])

  useEffect(() => {
    onSessionClearedRef.current = onSessionCleared
  }, [onSessionCleared])

  const transitionToLocked = useCallback((notice: string | null, error: string | null = null) => {
    phaseRef.current = 'locked'
    onSessionClearedRef.current?.()
    setAuthMethod(null)
    setServiceUnavailable(false)
    setAuthError(error)
    setSessionNotice(notice)
    setPhase('locked')
    setAuthEpoch((prev) => prev + 1)
  }, [])

  // Register global 401 listener once for the active app lifecycle
  useEffect(() => {
    registerUnauthorizedHandler((reason: string) => {
      // Ignore duplicate/concurrent 401s once already outside authenticated state
      if (phaseRef.current !== 'authenticated') {
        return
      }
      transitionToLocked(
        reason || 'Your session expired or is no longer valid. Unlock OpenModelHub to continue.',
      )
    })

    return () => {
      registerUnauthorizedHandler(null)
    }
  }, [transitionToLocked])

  const applyStatusSuccess = useCallback(
    (status: { authenticated: boolean; auth_method: AuthMethod | null }) => {
      if (status.authenticated) {
        phaseRef.current = 'authenticated'
        setAuthMethod(status.auth_method)
        setSessionNotice(null)
        setAuthError(null)
        setServiceUnavailable(false)
        setPhase('authenticated')
        setAuthEpoch((prev) => prev + 1)
      } else {
        phaseRef.current = 'locked'
        setAuthMethod(null)
        setPhase('locked')
      }
    },
    [],
  )

  const applyStatusFailure = useCallback((err: unknown) => {
    if (isApiError(err)) {
      if (err.kind === 'unauthorized') {
        phaseRef.current = 'locked'
        setAuthMethod(null)
        setServiceUnavailable(false)
        setAuthError(null)
        setPhase('locked')
        return
      }

      if (err.kind === 'unavailable' || err.kind === 'network') {
        phaseRef.current = 'error'
        setAuthMethod(null)
        setServiceUnavailable(true)
        setAuthError(err.message)
        setPhase('error')
        return
      }

      phaseRef.current = 'error'
      setAuthMethod(null)
      setServiceUnavailable(false)
      setAuthError(err.message)
      setPhase('error')
      return
    }

    phaseRef.current = 'error'
    setAuthMethod(null)
    setServiceUnavailable(true)
    setAuthError(
      err instanceof Error
        ? err.message
        : 'Unable to verify authentication status with the backend.',
    )
    setPhase('error')
  }, [])

  const checkAuthStatus = useCallback(async (): Promise<void> => {
    if (statusAbortRef.current) {
      statusAbortRef.current.abort()
    }
    const controller = new AbortController()
    statusAbortRef.current = controller

    phaseRef.current = 'checking'
    setPhase('checking')
    setAuthError(null)
    setServiceUnavailable(false)

    try {
      const status = await fetchAuthStatus(controller.signal)
      if (controller.signal.aborted) return
      applyStatusSuccess(status)
    } catch (err: unknown) {
      if (controller.signal.aborted || (err instanceof Error && err.name === 'AbortError')) {
        return
      }
      applyStatusFailure(err)
    } finally {
      if (statusAbortRef.current === controller) {
        statusAbortRef.current = null
      }
    }
  }, [applyStatusFailure, applyStatusSuccess])

  // Initial startup auth check (phase starts at 'checking')
  useEffect(() => {
    const controller = new AbortController()
    statusAbortRef.current = controller

    async function runInitialCheck() {
      try {
        const status = await fetchAuthStatus(controller.signal)
        if (controller.signal.aborted) return
        applyStatusSuccess(status)
      } catch (err: unknown) {
        if (controller.signal.aborted || (err instanceof Error && err.name === 'AbortError')) {
          return
        }
        applyStatusFailure(err)
      } finally {
        if (statusAbortRef.current === controller) {
          statusAbortRef.current = null
        }
      }
    }

    void runInitialCheck()

    return () => {
      controller.abort()
      if (statusAbortRef.current === controller) {
        statusAbortRef.current = null
      }
    }
  }, [applyStatusFailure, applyStatusSuccess])

  const unlock = useCallback(async (rawToken: string): Promise<boolean> => {
    const trimmed = rawToken.trim()
    if (!trimmed) {
      setAuthError('Enter the owner access token to unlock OpenModelHub.')
      return false
    }

    phaseRef.current = 'authenticating'
    setPhase('authenticating')
    setAuthError(null)
    setServiceUnavailable(false)

    try {
      await createAuthSession(trimmed)
      phaseRef.current = 'authenticated'
      setAuthMethod('session')
      setSessionNotice(null)
      setAuthError(null)
      setServiceUnavailable(false)
      setPhase('authenticated')
      setAuthEpoch((prev) => prev + 1)
      return true
    } catch (err: unknown) {
      if (isApiError(err)) {
        if (err.kind === 'unauthorized') {
          phaseRef.current = 'locked'
          setServiceUnavailable(false)
          setAuthError('The owner access token was rejected. Check the token and try again.')
          setPhase('locked')
          return false
        }

        if (err.kind === 'unavailable' || err.kind === 'network') {
          phaseRef.current = 'error'
          setServiceUnavailable(true)
          setAuthError(err.message)
          setPhase('error')
          return false
        }

        if (err.kind === 'forbidden') {
          phaseRef.current = 'locked'
          setServiceUnavailable(false)
          setAuthError(err.message)
          setPhase('locked')
          return false
        }

        phaseRef.current = 'locked'
        setServiceUnavailable(false)
        setAuthError(err.message)
        setPhase('locked')
        return false
      }

      phaseRef.current = 'error'
      setServiceUnavailable(true)
      setAuthError(
        err instanceof Error ? err.message : 'Unable to reach the authentication service.',
      )
      setPhase('error')
      return false
    }
  }, [])

  const logout = useCallback(async (): Promise<{ ok: boolean; error?: string }> => {
    try {
      await logoutAuthSessions()
      transitionToLocked('Signed out. Active browser sessions have been revoked across tabs.')
      return { ok: true }
    } catch (err: unknown) {
      if (isApiError(err) && err.kind === 'unauthorized') {
        // Already transitioned via global unauthorized handler or confirm lock
        if (phaseRef.current === 'authenticated') {
          transitionToLocked('Your session has already expired. Unlock OpenModelHub to continue.')
        }
        return { ok: true }
      }
      const msg =
        err instanceof Error
          ? err.message
          : 'Could not revoke the active backend session.'
      return { ok: false, error: msg }
    }
  }, [transitionToLocked])

  const completeRotationLock = useCallback(() => {
    transitionToLocked(
      'Owner access token rotated. Previous tokens and active sessions were revoked — unlock with your new token.',
    )
  }, [transitionToLocked])

  return {
    phase,
    authMethod,
    authError,
    sessionNotice,
    serviceUnavailable,
    authEpoch,
    checkAuthStatus,
    unlock,
    logout,
    completeRotationLock,
  }
}