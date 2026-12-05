import { register } from 'node:module'
register(new URL('./tsx_loader.mjs', import.meta.url))

import { JSDOM } from 'jsdom'

const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', {
  url: 'http://127.0.0.1:5173',
  pretendToBeVisual: true,
})

globalThis.window = dom.window as unknown as Window & typeof globalThis
globalThis.document = dom.window.document
;(dom.window.Element.prototype as unknown as Record<string, unknown>).attachEvent = () => {}
;(dom.window.Element.prototype as unknown as Record<string, unknown>).detachEvent = () => {}
Object.defineProperty(globalThis, 'sessionStorage', {
  value: dom.window.sessionStorage,
  configurable: true,
  writable: true,
})
Object.defineProperty(globalThis, 'localStorage', {
  value: dom.window.localStorage,
  configurable: true,
  writable: true,
})
Object.defineProperty(globalThis, 'navigator', {
  value: dom.window.navigator,
  configurable: true,
  writable: true,
})
globalThis.HTMLElement = dom.window.HTMLElement
globalThis.HTMLInputElement = dom.window.HTMLInputElement
globalThis.HTMLSelectElement = dom.window.HTMLSelectElement
globalThis.HTMLButtonElement = dom.window.HTMLButtonElement
globalThis.HTMLFormElement = dom.window.HTMLFormElement
globalThis.Event = dom.window.Event
globalThis.CustomEvent = dom.window.CustomEvent
globalThis.MouseEvent = dom.window.MouseEvent
globalThis.KeyboardEvent = dom.window.KeyboardEvent
globalThis.Node = dom.window.Node
globalThis.Element = dom.window.Element
globalThis.DocumentFragment = dom.window.DocumentFragment
globalThis.MutationObserver = dom.window.MutationObserver
globalThis.getComputedStyle = dom.window.getComputedStyle.bind(dom.window)
globalThis.requestAnimationFrame = (cb: FrameRequestCallback) => setTimeout(cb, 0) as unknown as number
globalThis.cancelAnimationFrame = (id: number) => clearTimeout(id)
;(globalThis as unknown as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true

import test from 'node:test'
import assert from 'node:assert/strict'
import React, { useRef, useState } from 'react'
import { act, cleanup, fireEvent, render, renderHook, waitFor } from '@testing-library/react'
import App from '../src/App.tsx'
import { SettingsView } from '../src/components/views/SettingsView.tsx'
import { useChatStream } from '../src/hooks/useChatStream.ts'
import { useConversationSession } from '../src/hooks/useConversationSession.ts'
import {
  ApiError,
  fetchAuthStatus,
  registerUnauthorizedHandler,
  streamChatMessage,
} from '../src/services/api.ts'
import type { ChatMessage, RuntimeStatus } from '../src/types/index.ts'

const SYNTHETIC_TOKEN = 'omh-synthetic-test-token-0001'
const SYNTHETIC_ROTATED_TOKEN = 'omh-synthetic-rotated-token-0002'

const MOCK_RUNTIME_STATUS: RuntimeStatus = {
  runtime: 'ollama',
  status: 'connected',
  model_count: 1,
  capabilities: {
    supports_chat: true,
    supports_chat_stream: true,
    can_list_models: true,
    can_pull_models: true,
    can_delete_models: true,
    has_byte_progress: true,
  },
}

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

async function flushSettledTick() {
  await act(async () => {
    await Promise.resolve()
    await new Promise((r) => setTimeout(r, 0))
  })
}

function setInputVal(el: Element | null, value: string) {
  assert.ok(el, 'Expected input element')
  act(() => {
    fireEvent.input(el, { target: { value } })
    fireEvent.change(el, { target: { value } })
  })
}

test('Phase 113D Frontend Authentication & Security suite', async (t) => {
  const originalFetch = globalThis.fetch

  function resetAll() {
    cleanup()
    registerUnauthorizedHandler(null)
    dom.window.localStorage.clear()
    dom.window.sessionStorage.clear()
    dom.window.history.replaceState({}, '', 'http://127.0.0.1:5173/')
  }

  t.afterEach(() => {
    resetAll()
    globalThis.fetch = originalFetch
  })

  // 1 & 19: Initial unauthenticated startup + no business requests before auth
  await t.test('1 & 19. Initial unauthenticated startup renders Unlock screen with zero business requests', async () => {
    const requestedUrls: string[] = []
    globalThis.fetch = async (input) => {
      const url = String(input)
      requestedUrls.push(url)
      if (url === '/api/auth/status') {
        return jsonResponse({ authenticated: false, auth_method: null })
      }
      return jsonResponse({ detail: 'Unexpected call' }, 500)
    }

    const { container } = render(React.createElement(App))
    await waitFor(() => {
      assert.ok(container.querySelector('[data-testid="unlock-screen"]'))
      assert.ok(container.querySelector('[data-testid="input-owner-token"]'))
    })

    assert.ok(container.textContent?.includes('OpenModelHub'))
    assert.equal(
      (container.querySelector('[data-testid="input-owner-token"]') as HTMLInputElement).type,
      'password',
    )
    assert.deepEqual(requestedUrls, ['/api/auth/status'])
    assert.equal(container.querySelector('.sidebar'), null)
  })

  // 2. Existing valid session unlocks directly and sends same-origin credentials
  await t.test('2. Existing valid session initializes authenticated workspace and loads runtime status', async () => {
    const calls: Array<{ url: string; credentials?: RequestCredentials; cache?: RequestCache }> = []
    globalThis.fetch = async (input, init) => {
      const url = String(input)
      calls.push({ url, credentials: init?.credentials, cache: init?.cache })
      if (url === '/api/auth/status') {
        return jsonResponse({ authenticated: true, auth_method: 'session' })
      }
      if (url === '/api/runtime/status') {
        return jsonResponse(MOCK_RUNTIME_STATUS)
      }
      return jsonResponse({}, 404)
    }

    const { container } = render(React.createElement(App))
    await waitFor(() => {
      assert.ok(container.querySelector('.sidebar'))
      assert.ok(calls.some((c) => c.url === '/api/runtime/status'))
      assert.ok(container.querySelector('.statusbar')?.textContent?.includes('Connected to Ollama'))
    })

    const authCall = calls.find((c) => c.url === '/api/auth/status')
    assert.equal(authCall?.credentials, 'same-origin')
    assert.equal(authCall?.cache, 'no-store')

    const runtimeCall = calls.find((c) => c.url === '/api/runtime/status')
    assert.ok(runtimeCall)
    assert.equal(runtimeCall.credentials, 'same-origin')
  })

  // 3. Successful unlock clears transient token input and loads runtime
  await t.test('3. Successful unlock authenticates via POST /api/auth/session, clears token, and opens workspace', async () => {
    let sessionActive = false
    let sessionPayload: Record<string, unknown> | null = null
    let sessionInit: RequestInit | undefined

    globalThis.fetch = async (input, init) => {
      const url = String(input)
      if (url === '/api/auth/status') {
        return jsonResponse({ authenticated: sessionActive, auth_method: sessionActive ? 'session' : null })
      }
      if (url === '/api/auth/session' && init?.method === 'POST') {
        sessionInit = init
        sessionPayload = JSON.parse(String(init.body))
        assert.equal(sessionPayload?.token, SYNTHETIC_TOKEN)
        sessionActive = true
        return jsonResponse({ authenticated: true, expires_in: 43200 })
      }
      if (url === '/api/runtime/status' && sessionActive) {
        return jsonResponse(MOCK_RUNTIME_STATUS)
      }
      return jsonResponse({ detail: 'Authentication required.' }, 401)
    }

    const { container } = render(React.createElement(App))
    await waitFor(() => {
      assert.ok(container.querySelector('[data-testid="input-owner-token"]'))
    })

    const tokenInput = container.querySelector('[data-testid="input-owner-token"]') as HTMLInputElement
    setInputVal(tokenInput, SYNTHETIC_TOKEN)

    act(() => {
      fireEvent.submit(tokenInput.form!)
    })

    await waitFor(() => {
      assert.ok(container.querySelector('.sidebar'))
      assert.ok(container.querySelector('.statusbar')?.textContent?.includes('Connected to Ollama'))
    })

    assert.equal(sessionInit?.credentials, 'same-origin')
    assert.equal(sessionInit?.cache, 'no-store')
    assert.equal(container.querySelector('[data-testid="unlock-screen"]'), null)
  })

  // 4. Invalid owner token displays safe error without echoing token or leaking partial clues
  await t.test('4. Invalid owner token rejects cleanly without echoing token in error or DOM', async () => {
    globalThis.fetch = async (input, init) => {
      const url = String(input)
      if (url === '/api/auth/status') {
        return jsonResponse({ authenticated: false, auth_method: null })
      }
      if (url === '/api/auth/session' && init?.method === 'POST') {
        return jsonResponse({ detail: 'Invalid owner access token.' }, 401)
      }
      return jsonResponse({}, 401)
    }

    const { container } = render(React.createElement(App))
    await waitFor(() => {
      assert.ok(container.querySelector('[data-testid="input-owner-token"]'))
    })

    const badToken = 'synthetic-wrong-secret-xyz'
    const tokenInput = container.querySelector('[data-testid="input-owner-token"]') as HTMLInputElement
    setInputVal(tokenInput, badToken)

    act(() => {
      fireEvent.click(container.querySelector('[data-testid="btn-unlock"]')!)
    })

    await waitFor(() => {
      assert.ok(container.querySelector('[data-testid="unlock-error-banner"]'))
    })

    const errBanner = container.querySelector('[data-testid="unlock-error-banner"]')
    assert.ok(errBanner)
    assert.ok(!errBanner.textContent?.includes(badToken))
    assert.equal(container.querySelector('.sidebar'), null)
  })

  // 5. Backend unavailable displays unreachable banner with retry recovery
  await t.test('5. Backend network failure shows connection error (not invalid token) and retries cleanly', async () => {
    let reachBackend = false
    globalThis.fetch = async (input) => {
      const url = String(input)
      if (!reachBackend) {
        throw new TypeError('Failed to fetch')
      }
      if (url === '/api/auth/status') {
        return jsonResponse({ authenticated: false, auth_method: null })
      }
      return jsonResponse({}, 404)
    }

    const { container } = render(React.createElement(App))
    await waitFor(() => {
      assert.ok(container.querySelector('[data-testid="unlock-error-banner"]'))
      assert.ok(container.querySelector('[data-testid="btn-retry-auth-check"]'))
    })

    const errBanner = container.querySelector('[data-testid="unlock-error-banner"]')
    assert.ok(errBanner)
    assert.ok(!errBanner.textContent?.toLowerCase().includes('invalid owner access token'))

    reachBackend = true
    act(() => {
      fireEvent.click(container.querySelector('[data-testid="btn-retry-auth-check"]')!)
    })

    await waitFor(() => {
      assert.ok(container.querySelector('[data-testid="input-owner-token"]'))
      assert.equal(container.querySelector('[data-testid="unlock-error-banner"]'), null)
    })
  })

  // 6. AuthService unavailable (503) and policy rejection (403) distinguished cleanly
  await t.test('6. HTTP 503 AuthService unavailable and HTTP 403 policy rejection are distinguished from 401', async () => {
    globalThis.fetch = async () =>
      jsonResponse({ detail: 'Authentication service is not initialized.' }, 503)

    const { container } = render(React.createElement(App))
    await waitFor(() => {
      assert.ok(container.querySelector('[data-testid="unlock-error-banner"]'))
    })

    const errBanner = container.querySelector('[data-testid="unlock-error-banner"]')
    assert.ok(errBanner)
    assert.ok(errBanner.textContent?.includes('Backend authentication unavailable'))
    assert.ok(errBanner.textContent?.includes('Authentication service is not initialized'))
    cleanup()

    globalThis.fetch = async () =>
      jsonResponse({ detail: 'Origin rejected by Host policy.', error_code: 'disallowed_origin' }, 403)

    await assert.rejects(
      () => fetchAuthStatus(),
      (err: unknown) =>
        err instanceof ApiError &&
        err.kind === 'forbidden' &&
        err.status === 403 &&
        err.errorCode === 'disallowed_origin',
    )
  })

  // 7 & 8. Session expiration & global 401 handling without infinite retry loops
  await t.test('7 & 8. Session expiration returns HTTP 401 -> locks app immediately without retry loop', async () => {
    let runtimeStatusCalls = 0
    let sessionValid = true

    globalThis.fetch = async (input) => {
      const url = String(input)
      if (url === '/api/auth/status') {
        return jsonResponse({ authenticated: true, auth_method: 'session' })
      }
      if (url === '/api/runtime/status') {
        runtimeStatusCalls += 1
        if (!sessionValid) {
          return jsonResponse({ detail: 'Session has expired.' }, 401)
        }
        return jsonResponse(MOCK_RUNTIME_STATUS)
      }
      if (url === '/api/settings/runtime') {
        return jsonResponse({ detail: 'Session has expired.' }, 401)
      }
      return jsonResponse({}, 404)
    }

    const { container } = render(React.createElement(App))
    await waitFor(() => {
      assert.ok(container.querySelector('.sidebar'))
      assert.ok(runtimeStatusCalls >= 1)
      assert.ok(container.querySelector('.statusbar')?.textContent?.includes('Connected to Ollama'))
    })

    sessionValid = false
    const callsBeforeExpiry = runtimeStatusCalls

    // Navigate to Settings -> GET /api/settings/runtime returns 401
    const settingsBtn = Array.from(container.querySelectorAll('.nav-item')).find((b) =>
      b.textContent?.includes('Settings'),
    ) as HTMLButtonElement
    act(() => {
      fireEvent.click(settingsBtn)
    })

    await waitFor(() => {
      assert.ok(container.querySelector('[data-testid="unlock-screen"]'))
      assert.ok(
        container.querySelector('[data-testid="unlock-session-notice"]')?.textContent?.includes('Session has expired'),
      )
    })
    assert.equal(runtimeStatusCalls, callsBeforeExpiry)
  })

  // 9. Private content clearing on logout
  await t.test('9. Logout clears private conversation content from memory and returns to unlock screen', async () => {
    let sessionValid = true

    globalThis.fetch = async (input, init) => {
      const url = String(input)
      if (url === '/api/auth/status') {
        return jsonResponse({ authenticated: sessionValid, auth_method: sessionValid ? 'session' : null })
      }
      if (url === '/api/runtime/status') {
        return jsonResponse(MOCK_RUNTIME_STATUS)
      }
      if (url === '/api/models') {
        return jsonResponse({ runtime: 'ollama', models: [{ name: 'llama3:8b', model: 'llama3:8b', size: 100 }], count: 1 })
      }
      if (url === '/api/conversations' && (!init?.method || init.method === 'GET')) {
        return jsonResponse([
          {
            id: 'conv-secret',
            model: 'llama3:8b',
            title: 'Private Tax Draft',
            created_at: '2026-12-01T00:00:00Z',
            updated_at: '2026-12-01T00:00:00Z',
          },
        ])
      }
      if (url === '/api/conversations/conv-secret') {
        return jsonResponse({
          id: 'conv-secret',
          model: 'llama3:8b',
          title: 'Private Tax Draft',
          created_at: '2026-12-01T00:00:00Z',
          updated_at: '2026-12-01T00:00:00Z',
          messages: [
            {
              id: 'm1',
              conversation_id: 'conv-secret',
              sequence_number: 1,
              role: 'user',
              content: 'CONFIDENTIAL SALARY SECRET',
              status: 'completed',
              created_at: '2026-12-01T00:00:00Z',
            },
          ],
        })
      }
      if (url === '/api/settings/runtime') {
        return jsonResponse({
          runtime_type: 'ollama',
          base_url: 'http://127.0.0.1:11434',
          connect_timeout_seconds: 5,
          request_timeout_seconds: 180,
          config_source: 'default',
          connected: true,
          latency_ms: 5,
          diagnostic: null,
        })
      }
      if (url === '/api/auth/logout' && init?.method === 'POST') {
        sessionValid = false
        return jsonResponse({ authenticated: false, revoked: true, scope: 'all_sessions' })
      }
      return jsonResponse({}, 404)
    }

    const { container } = render(React.createElement(App))
    await waitFor(() => {
      assert.ok(container.querySelector('.sidebar'))
      assert.ok(container.querySelector('.statusbar')?.textContent?.includes('Connected to Ollama'))
    })

    // Open Chat -> private message loads
    const chatBtn = Array.from(container.querySelectorAll('.nav-item')).find((b) =>
      b.textContent?.includes('Chat'),
    ) as HTMLButtonElement
    act(() => {
      fireEvent.click(chatBtn)
    })
    await waitFor(() => {
      assert.ok(container.textContent?.includes('CONFIDENTIAL SALARY SECRET'))
    })

    // Go to Settings and Lock / Sign Out
    const settingsBtn = Array.from(container.querySelectorAll('.nav-item')).find((b) =>
      b.textContent?.includes('Settings'),
    ) as HTMLButtonElement
    act(() => {
      fireEvent.click(settingsBtn)
    })
    await waitFor(() => {
      assert.ok(container.querySelector('[data-testid="btn-logout"]'))
    })

    act(() => {
      fireEvent.click(container.querySelector('[data-testid="btn-logout"]')!)
    })
    await waitFor(() => {
      assert.ok(container.querySelector('[data-testid="unlock-screen"]'))
    })

    assert.ok(!container.textContent?.includes('CONFIDENTIAL SALARY SECRET'))
    assert.ok(!container.textContent?.includes('Private Tax Draft'))

    // Verify resetSessionState directly clears conversations too
    const { result } = renderHook(() =>
      useConversationSession({ selectedModel: 'llama3:8b' }),
    )
    await act(async () => {
      await result.current.initialize('llama3:8b')
    })
    assert.equal(result.current.conversations.length, 1)
    act(() => {
      result.current.resetSessionState()
    })
    assert.equal(result.current.conversations.length, 0)
    assert.equal(result.current.messages.length, 0)
    assert.equal(result.current.currentConversationId, null)
  })

  // 10 & 11. Logout / unmount during active streaming + late async responses rejected
  await t.test('10 & 11. Logout during active streaming aborts stream and rejects late callbacks/responses', async () => {
    let capturedAbortSignal: AbortSignal | undefined
    let resolveDelayedConv!: (res: Response) => void

    const encoder = new TextEncoder()
    let streamController: ReadableStreamDefaultController<Uint8Array> | null = null

    globalThis.fetch = async (input, init) => {
      const url = String(input)
      if (url === '/api/chat/stream') {
        capturedAbortSignal = init?.signal ?? undefined
        const body = new ReadableStream<Uint8Array>({
          start(controller) {
            streamController = controller
            controller.enqueue(encoder.encode('event: delta\ndata: {"content":"partial"}\n\n'))
          },
        })
        return new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
      }
      if (url === '/api/conversations' && (!init?.method || init.method === 'GET')) {
        return new Promise<Response>((resolve) => {
          resolveDelayedConv = resolve
        })
      }
      return jsonResponse({}, 404)
    }

    const streamHook = renderHook(() => {
      const [messages, setMessages] = useState<ChatMessage[]>([])
      const convRef = useRef<string | null>('conv-1')
      return {
        messages,
        stream: useChatStream({
          selectedModel: 'llama3:8b',
          currentConversationId: 'conv-1',
          activeConversationIdRef: convRef,
          messages,
          setMessages,
          ensureConversation: async () => 'conv-1',
          reconcileConversationMetadata: async () => {},
          temperature: 0.7,
          maxTokens: 512,
          systemPrompt: '',
        }),
      }
    })

    const sessionHook = renderHook(() =>
      useConversationSession({ selectedModel: 'llama3:8b' }),
    )

    // Start streaming and start a slow conversation fetch
    act(() => {
      void streamHook.result.current.stream.submitMessage('Hello')
      void sessionHook.result.current.initialize('llama3:8b')
    })
    await waitFor(() => {
      assert.ok(capturedAbortSignal)
      assert.equal(typeof resolveDelayedConv, 'function')
    })

    assert.equal(capturedAbortSignal?.aborted, false)

    // Simulate logout/unmount mid-flight
    streamHook.unmount()
    sessionHook.unmount()

    assert.equal(capturedAbortSignal?.aborted, true)

    // Deliver late SSE chunk & delayed fetch response after unmount
    try {
      streamController?.enqueue(encoder.encode('event: delta\ndata: {"content":" LATE LEAK"}\n\n'))
    } catch {
      // Stream may already reject/close on abort
    }
    resolveDelayedConv(
      jsonResponse([
        {
          id: 'late-conv',
          model: 'llama3:8b',
          title: 'Late Secret',
          created_at: '2026-12-01T00:00:00Z',
          updated_at: '2026-12-01T00:00:00Z',
        },
      ]),
    )
    await flushSettledTick()

    assert.equal(sessionHook.result.current.conversations.length, 0)
  })

  // 12, 13, 14, 15. Token rotation: confirmation required, failure no-retry, copy + acknowledgment -> lock
  await t.test('12, 13, 14, 15. Owner token rotation requires fresh confirmation, handles failures without retry, enforces copy & acknowledgment', async () => {
    let rotateCalls = 0
    let lockTriggered = false
    let rotateMode: 'wrong_confirm' | 'network_fail' | 'success' = 'wrong_confirm'
    let copiedText = ''
    const origClipboardDesc = Object.getOwnPropertyDescriptor(globalThis.navigator, 'clipboard')

    Object.defineProperty(globalThis.navigator, 'clipboard', {
      value: {
        writeText: async (text: string) => {
          copiedText = text
        },
      },
      configurable: true,
    })

    try {
      globalThis.fetch = async (input, init) => {
        const url = String(input)
        if (url === '/api/settings/runtime') {
          return jsonResponse({
            runtime_type: 'ollama',
            base_url: 'http://127.0.0.1:11434',
            connect_timeout_seconds: 5,
            request_timeout_seconds: 180,
            config_source: 'default',
            connected: true,
            latency_ms: 8,
            diagnostic: null,
          })
        }
        if (url === '/api/auth/rotate' && init?.method === 'POST') {
          rotateCalls += 1
          if (rotateMode === 'network_fail') {
            throw new TypeError('Network dropped')
          }
          if (rotateMode === 'wrong_confirm') {
            return jsonResponse({ detail: 'Current owner token confirmation failed.' }, 401)
          }
          return jsonResponse({
            rotated: true,
            new_token: SYNTHETIC_ROTATED_TOKEN,
            sessions_revoked: true,
          })
        }
        return jsonResponse({}, 404)
      }

      const { container } = render(
        React.createElement(SettingsView, {
          onRotationComplete: () => {
            lockTriggered = true
          },
        }),
      )
      await waitFor(() => {
        assert.ok(container.querySelector('[data-testid="btn-start-rotate"]'))
      })

      // Open rotation confirmation
      fireEvent.click(container.querySelector('[data-testid="btn-start-rotate"]')!)
      assert.ok(container.querySelector('[data-testid="rotate-confirm-form"]'))

      // 14a: Blank submission blocked client-side without calling backend
      act(() => {
        fireEvent.click(container.querySelector('[data-testid="btn-confirm-rotate"]')!)
      })
      await waitFor(() => {
        assert.ok(container.querySelector('[data-testid="rotate-error-banner"]'))
      })
      assert.equal(rotateCalls, 0)

      // 14b: Wrong confirmation token does NOT trigger global session expiration or succeed
      let unauthorizedFired = false
      registerUnauthorizedHandler(() => {
        unauthorizedFired = true
      })
      setInputVal(container.querySelector('[data-testid="input-current-owner-token"]'), 'wrong-token')
      act(() => {
        fireEvent.click(container.querySelector('[data-testid="btn-confirm-rotate"]')!)
      })
      await waitFor(() => {
        assert.equal(rotateCalls, 1)
        assert.ok(container.querySelector('[data-testid="rotate-error-banner"]')?.textContent?.includes('confirmation failed'))
      })
      assert.equal(unauthorizedFired, false)

      // 13: Network failure does NOT auto-retry and shows no token result
      rotateMode = 'network_fail'
      act(() => {
        fireEvent.click(container.querySelector('[data-testid="btn-confirm-rotate"]')!)
      })
      await waitFor(() => {
        assert.equal(rotateCalls, 2)
        const banner = container.querySelector('[data-testid="rotate-error-banner"]')?.textContent ?? ''
        assert.ok(banner.length > 0 && !banner.includes('confirmation failed'))
      })
      assert.equal(container.querySelector('[data-testid="rotate-result-panel"]'), null)

      // 12 & 15: Success shows new token, disables Test/Save, enforces ack checkbox, copies cleanly
      rotateMode = 'success'
      setInputVal(container.querySelector('[data-testid="input-current-owner-token"]'), SYNTHETIC_TOKEN)
      act(() => {
        fireEvent.click(container.querySelector('[data-testid="btn-confirm-rotate"]')!)
      })
      await waitFor(() => {
        assert.equal(rotateCalls, 3)
        assert.equal(container.querySelector('[data-testid="rotated-new-token"]')?.textContent, SYNTHETIC_ROTATED_TOKEN)
      })

      assert.equal(
        (container.querySelector('[data-testid="btn-test-connection"]') as HTMLButtonElement).disabled,
        true,
      )

      const finishBtn = container.querySelector('[data-testid="btn-finish-rotation"]') as HTMLButtonElement
      assert.equal(finishBtn.disabled, true)

      act(() => {
        fireEvent.click(container.querySelector('[data-testid="btn-copy-new-token"]')!)
      })
      await waitFor(() => {
        assert.equal(copiedText, SYNTHETIC_ROTATED_TOKEN)
        assert.equal(container.querySelector('[data-testid="btn-copy-new-token"]')?.textContent, 'Copied')
      })

      // Still not locked until user acknowledges saving the new token
      assert.equal(lockTriggered, false)
      fireEvent.click(container.querySelector('[data-testid="checkbox-confirm-saved"]')!)
      assert.equal(finishBtn.disabled, false)

      fireEvent.click(finishBtn)
      assert.equal(lockTriggered, true)
    } finally {
      if (origClipboardDesc) {
        Object.defineProperty(globalThis.navigator, 'clipboard', origClipboardDesc)
      }
    }
  })

  // 16 & 17. Reload persistence & no permanent token storage
  await t.test('16 & 17. Persisted session survives page reload without localStorage/sessionStorage credentials', async () => {
    let hasSessionCookie = false
    let runtimeLoadCount = 0
    globalThis.fetch = async (input, init) => {
      const url = String(input)
      if (url === '/api/auth/status') {
        return jsonResponse({ authenticated: hasSessionCookie, auth_method: hasSessionCookie ? 'session' : null })
      }
      if (url === '/api/auth/session' && init?.method === 'POST') {
        hasSessionCookie = true
        return jsonResponse({ authenticated: true, expires_in: 43200 })
      }
      if (url === '/api/runtime/status' && hasSessionCookie) {
        runtimeLoadCount += 1
        return jsonResponse(MOCK_RUNTIME_STATUS)
      }
      return jsonResponse({}, 401)
    }

    // Mount 1: unlock
    const first = render(React.createElement(App))
    await waitFor(() => {
      assert.ok(first.container.querySelector('[data-testid="input-owner-token"]'))
    })
    setInputVal(first.container.querySelector('[data-testid="input-owner-token"]'), SYNTHETIC_TOKEN)
    act(() => {
      fireEvent.click(first.container.querySelector('[data-testid="btn-unlock"]')!)
    })
    await waitFor(() => {
      assert.ok(first.container.querySelector('.sidebar'))
      assert.ok(runtimeLoadCount >= 1)
      assert.ok(first.container.querySelector('.statusbar')?.textContent?.includes('Connected to Ollama'))
    })
    first.unmount()

    // Check browser storage contains zero token secrets
    for (let i = 0; i < dom.window.localStorage.length; i += 1) {
      const key = dom.window.localStorage.key(i)!
      assert.ok(!dom.window.localStorage.getItem(key)?.includes(SYNTHETIC_TOKEN))
    }
    assert.equal(dom.window.sessionStorage.length, 0)

    // Mount 2 (reload simulation): session cookie intact -> unlocks without re-entering token
    const prevRuntimeLoads = runtimeLoadCount
    const reloaded = render(React.createElement(App))
    await waitFor(() => {
      assert.ok(reloaded.container.querySelector('.sidebar'))
      assert.ok(runtimeLoadCount > prevRuntimeLoads)
      assert.ok(reloaded.container.querySelector('.statusbar')?.textContent?.includes('Connected to Ollama'))
    })
    assert.equal(reloaded.container.querySelector('[data-testid="unlock-screen"]'), null)
  })

  // 18. No URL-fragment credential bootstrap
  await t.test('18. URL fragment or query parameters never auto-authenticate or populate token inputs', async () => {
    dom.window.history.replaceState(
      {},
      '',
      `http://127.0.0.1:5173/?token=${SYNTHETIC_TOKEN}#token=${SYNTHETIC_TOKEN}`,
    )

    let sessionPostCount = 0
    globalThis.fetch = async (input, init) => {
      const url = String(input)
      if (url === '/api/auth/status') {
        return jsonResponse({ authenticated: false, auth_method: null })
      }
      if (url === '/api/auth/session' && init?.method === 'POST') {
        sessionPostCount += 1
      }
      return jsonResponse({}, 401)
    }

    const { container } = render(React.createElement(App))
    await waitFor(() => {
      assert.ok(container.querySelector('[data-testid="unlock-screen"]'))
      assert.ok(container.querySelector('[data-testid="input-owner-token"]'))
    })

    assert.equal(sessionPostCount, 0)
    const input = container.querySelector('[data-testid="input-owner-token"]') as HTMLInputElement
    assert.equal(input.value, '')
  })

  // 20. Authenticated SSE compatibility & 401 pre-stream failure
  await t.test('20. Authenticated SSE sends same-origin cookie and rejects 401 before SSE parsing', async () => {
    const encoder = new TextEncoder()
    let seenCredentials: RequestCredentials | undefined

    globalThis.fetch = async (_input, init) => {
      seenCredentials = init?.credentials
      const body = new ReadableStream<Uint8Array>({
        start(c) {
          c.enqueue(encoder.encode('event: delta\ndata: {"content":"hi"}\n\n'))
          c.enqueue(encoder.encode('event: done\ndata: {"done":true}\n\n'))
          c.close()
        },
      })
      return new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
    }

    const deltas: string[] = []
    let sseErrors = 0
    await streamChatMessage(
      { model: 'llama3:8b', message: 'hello' },
      {
        onDelta: (txt) => deltas.push(txt),
        onDone: () => {},
        onError: () => {
          sseErrors += 1
        },
      },
    )
    assert.equal(seenCredentials, 'same-origin')
    assert.deepEqual(deltas, ['hi'])
    assert.equal(sseErrors, 0)

    // 401 response on SSE must fail with ApiError('unauthorized') and trigger handler without SSE error callback
    let global401Called = false
    registerUnauthorizedHandler(() => {
      global401Called = true
    })
    globalThis.fetch = async () =>
      jsonResponse({ detail: 'Authentication required.' }, 401)

    await assert.rejects(
      () =>
        streamChatMessage(
          { model: 'llama3:8b', message: 'hello' },
          {
            onDelta: () => {},
            onDone: () => {},
            onError: () => {
              sseErrors += 1
            },
          },
        ),
      (err: unknown) => err instanceof ApiError && err.kind === 'unauthorized' && err.status === 401,
    )
    assert.equal(global401Called, true)
    assert.equal(sseErrors, 0)
  })

  // First-launch instructions & zero console credential logging
  await t.test('21. First-launch owner token instructions toggle cleanly and never log credentials', async () => {
    const loggedArgs: string[] = []
    const origLog = console.log
    const origWarn = console.warn
    const origError = console.error
    console.log = (...args: unknown[]) => loggedArgs.push(args.map(String).join(' '))
    console.warn = (...args: unknown[]) => loggedArgs.push(args.map(String).join(' '))
    console.error = (...args: unknown[]) => loggedArgs.push(args.map(String).join(' '))

    try {
      globalThis.fetch = async (input, init) => {
        const url = String(input)
        if (url === '/api/auth/status') {
          return jsonResponse({ authenticated: false, auth_method: null })
        }
        if (url === '/api/auth/session' && init?.method === 'POST') {
          return jsonResponse({ detail: 'Invalid owner access token.' }, 401)
        }
        return jsonResponse({}, 401)
      }

      const { container } = render(React.createElement(App))
      await waitFor(() => {
        assert.ok(container.querySelector('[data-testid="btn-toggle-first-launch-help"]'))
      })

      const toggleBtn = container.querySelector('[data-testid="btn-toggle-first-launch-help"]') as HTMLButtonElement
      assert.equal(toggleBtn.getAttribute('aria-expanded'), 'false')
      assert.equal(container.querySelector('[data-testid="first-launch-guide"]'), null)

      fireEvent.click(toggleBtn)
      assert.equal(toggleBtn.getAttribute('aria-expanded'), 'true')
      const guide = container.querySelector('[data-testid="first-launch-guide"]')
      assert.ok(guide?.textContent?.includes('.owner_token'))

      setInputVal(container.querySelector('[data-testid="input-owner-token"]'), SYNTHETIC_TOKEN)
      act(() => {
        fireEvent.click(container.querySelector('[data-testid="btn-unlock"]')!)
      })
      await waitFor(() => {
        assert.ok(container.querySelector('[data-testid="unlock-error-banner"]'))
      })

      assert.equal(loggedArgs.some((line) => line.includes(SYNTHETIC_TOKEN)), false)
    } finally {
      console.log = origLog
      console.warn = origWarn
      console.error = origError
    }
  })
})
