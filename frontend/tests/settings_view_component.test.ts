import { JSDOM } from 'jsdom'

const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', {
  url: 'http://localhost:3000',
  pretendToBeVisual: true,
})

globalThis.window = dom.window as unknown as Window & typeof globalThis
globalThis.document = dom.window.document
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
globalThis.requestAnimationFrame = (cb: FrameRequestCallback) => setTimeout(cb, 16) as unknown as number
globalThis.cancelAnimationFrame = (id: number) => clearTimeout(id)
;(globalThis as unknown as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true

import test from 'node:test'
import assert from 'node:assert/strict'
import React from 'react'
import { render, fireEvent, cleanup, act } from '@testing-library/react'
import { SettingsView, type SettingsViewProps } from '../src/components/views/SettingsView.tsx'
import {
  saveRuntimeSettings,
  fetchInstalledModels,
  syncRegistryModels,
  sendChatMessage,
  fetchRuntimeStatus,
} from '../src/services/api.ts'
import type {
  RuntimeSettingsResponse,
  RuntimeSettingsTestResponse,
} from '../src/types/index.ts'

// Mock Data
function createDefaultSettings(): RuntimeSettingsResponse {
  return {
    runtime_type: 'ollama',
    base_url: 'http://127.0.0.1:11434',
    connect_timeout_seconds: 5.0,
    request_timeout_seconds: 180.0,
    config_source: 'default',
    connected: true,
    latency_ms: 14,
    diagnostic: null,
    supported_runtimes: [
      { runtime_type: 'ollama', default_base_url: 'http://127.0.0.1:11434' },
      { runtime_type: 'openai_compatible', default_base_url: 'http://127.0.0.1:1234' },
    ],
  }
}

// Global fetch mock handler
let currentSettings: RuntimeSettingsResponse = createDefaultSettings()
let customFetchHandler: ((url: string, init?: RequestInit) => Promise<Response> | null) | null = null

function setupMockFetch() {
  currentSettings = createDefaultSettings()
  customFetchHandler = null

  globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === 'string' ? input : input.toString()

    if (customFetchHandler) {
      const res = customFetchHandler(url, init)
      if (res) return res
    }

    if (url.includes('/api/settings/runtime/test') && init?.method === 'POST') {
      const body = JSON.parse(init.body as string)
      const testRes: RuntimeSettingsTestResponse = {
        connected: true,
        latency_ms: 12,
        diagnostic: null,
        normalized_base_url: body.base_url,
      }
      return new Response(JSON.stringify(testRes), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    if (url.includes('/api/settings/runtime') && init?.method === 'PUT') {
      const body = JSON.parse(init.body as string)
      currentSettings = {
        runtime_type: body.runtime_type || 'ollama',
        base_url: body.base_url,
        connect_timeout_seconds: body.connect_timeout_seconds ?? 5.0,
        request_timeout_seconds: body.request_timeout_seconds ?? 180.0,
        config_source: 'saved',
        connected: true,
        latency_ms: 15,
        diagnostic: null,
        supported_runtimes: currentSettings.supported_runtimes,
      }
      return new Response(JSON.stringify(currentSettings), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    if (url.includes('/api/settings/runtime')) {
      return new Response(JSON.stringify(currentSettings), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    return new Response('Not Found', { status: 404 })
  }
}

function resetTestEnvironment() {
  dom.window.sessionStorage.clear()
  dom.window.localStorage.clear()
  cleanup()
  setupMockFetch()
}

async function renderSettingsView(props: SettingsViewProps = {}) {
  const rendered = render(React.createElement(SettingsView, props))
  await act(async () => {
    await new Promise((r) => setTimeout(r, 20))
  })
  return rendered
}

function changeInput(element: Element | null, value: string) {
  assert.ok(element, 'Input element must exist')
  act(() => {
    fireEvent.input(element, { target: { value } })
    fireEvent.change(element, { target: { value } })
  })
}

function changeSelect(element: Element | null, value: string) {
  assert.ok(element, 'Select element must exist')
  act(() => {
    fireEvent.change(element, { target: { value } })
  })
}

async function clickButton(button: Element | null) {
  assert.ok(button, 'Button element must exist')
  await act(async () => {
    fireEvent.click(button)
    await new Promise((r) => setTimeout(r, 20))
  })
}

test('SettingsView component test suite', async (t) => {
  await t.test('1. initial mount fetches and displays runtime settings', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    const connectInput = container.querySelector('[data-testid="input-connect-timeout"]') as HTMLInputElement
    const requestInput = container.querySelector('[data-testid="input-request-timeout"]') as HTMLInputElement
    const configBadge = container.querySelector('[data-testid="config-source-badge"]') as HTMLElement
    const connBadge = container.querySelector('[data-testid="connection-status-badge"]') as HTMLElement
    const saveBtn = container.querySelector('[data-testid="btn-save-settings"]') as HTMLButtonElement

    assert.equal(baseUrlInput.value, 'http://127.0.0.1:11434')
    assert.equal(connectInput.value, '5')
    assert.equal(requestInput.value, '180')
    assert.ok(configBadge.textContent?.includes('DEFAULT CONFIG'))
    assert.ok(connBadge.textContent?.includes('CONNECTED'))
    assert.ok(connBadge.textContent?.includes('14 ms'))
    assert.equal(saveBtn.disabled, true)
    cleanup()
  })

  await t.test('2. initial mount renders loading state while settings are being fetched', async () => {
    resetTestEnvironment()
    let resolvePromise: ((res: Response) => void) | null = null
    const pendingPromise = new Promise<Response>((resolve) => {
      resolvePromise = resolve
    })

    customFetchHandler = (url) => {
      if (url.includes('/api/settings/runtime')) {
        return pendingPromise
      }
      return null
    }

    const { container } = render(React.createElement(SettingsView))
    const loadingEl = container.querySelector('[data-testid="settings-loading"]')
    assert.ok(loadingEl, 'Loading element must be present initially')

    await act(async () => {
      if (resolvePromise) {
        resolvePromise(
          new Response(JSON.stringify(createDefaultSettings()), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          }),
        )
      }
      await new Promise((r) => setTimeout(r, 20))
    })

    const loadingAfter = container.querySelector('[data-testid="settings-loading"]')
    assert.equal(loadingAfter, null)
    cleanup()
  })

  await t.test('3. initial mount handles fetch failure gracefully with an error banner', async () => {
    resetTestEnvironment()
    customFetchHandler = (url) => {
      if (url.includes('/api/settings/runtime')) {
        return Promise.resolve(
          new Response(JSON.stringify({ detail: 'Backend service unavailable' }), {
            status: 503,
            headers: { 'Content-Type': 'application/json' },
          }),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()
    const errorBanner = container.querySelector('[data-testid="settings-load-error"]')
    assert.ok(errorBanner?.textContent?.includes('Backend service unavailable'))
    cleanup()
  })

  await t.test('4. dirty state tracking: changing Base URL marks form as dirty and enables Save button', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    const saveBtn = container.querySelector('[data-testid="btn-save-settings"]') as HTMLButtonElement

    assert.equal(container.querySelector('[data-testid="unsaved-badge"]'), null)
    assert.equal(saveBtn.disabled, true)

    changeInput(baseUrlInput, 'http://192.168.1.100:11434')

    assert.ok(container.querySelector('[data-testid="unsaved-badge"]'))
    assert.equal(saveBtn.disabled, false)
    cleanup()
  })

  await t.test('5. dirty state tracking: changing Connect Timeout marks form as dirty and enables Save button', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    const connectInput = container.querySelector('[data-testid="input-connect-timeout"]') as HTMLInputElement
    const saveBtn = container.querySelector('[data-testid="btn-save-settings"]') as HTMLButtonElement

    changeInput(connectInput, '10')

    assert.ok(container.querySelector('[data-testid="unsaved-badge"]'))
    assert.equal(saveBtn.disabled, false)
    cleanup()
  })

  await t.test('6. dirty state tracking: changing Request Timeout marks form as dirty and enables Save button', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    const requestInput = container.querySelector('[data-testid="input-request-timeout"]') as HTMLInputElement
    const saveBtn = container.querySelector('[data-testid="btn-save-settings"]') as HTMLButtonElement

    changeInput(requestInput, '300')

    assert.ok(container.querySelector('[data-testid="unsaved-badge"]'))
    assert.equal(saveBtn.disabled, false)
    cleanup()
  })

  await t.test('7. dirty state tracking: restoring original values marks form as not dirty and disables Save button', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    const saveBtn = container.querySelector('[data-testid="btn-save-settings"]') as HTMLButtonElement

    changeInput(baseUrlInput, 'http://10.0.0.1:11434')
    assert.ok(container.querySelector('[data-testid="unsaved-badge"]'))
    assert.equal(saveBtn.disabled, false)

    changeInput(baseUrlInput, 'http://127.0.0.1:11434')
    assert.equal(container.querySelector('[data-testid="unsaved-badge"]'), null)
    assert.equal(saveBtn.disabled, true)
    cleanup()
  })

  await t.test('8. dirty state tracking: Discard Changes button reverts inputs and clears dirty state', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    const saveBtn = container.querySelector('[data-testid="btn-save-settings"]') as HTMLButtonElement

    changeInput(baseUrlInput, 'http://custom-host:11434')
    assert.ok(container.querySelector('[data-testid="unsaved-badge"]'))

    const revertBtn = container.querySelector('[data-testid="btn-revert-settings"]') as HTMLButtonElement
    await clickButton(revertBtn)

    assert.equal(baseUrlInput.value, 'http://127.0.0.1:11434')
    assert.equal(container.querySelector('[data-testid="unsaved-badge"]'), null)
    assert.equal(saveBtn.disabled, true)
    cleanup()
  })

  await t.test('9. Save button is disabled when form is not dirty', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    const saveBtn = container.querySelector('[data-testid="btn-save-settings"]') as HTMLButtonElement
    assert.equal(saveBtn.disabled, true)
    cleanup()
  })

  await t.test('10. Test Connection button sends current (unsaved) form values to /api/settings/runtime/test', async () => {
    resetTestEnvironment()
    let capturedPayload: Record<string, unknown> | null = null
    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime/test') && init?.method === 'POST') {
        capturedPayload = JSON.parse(init.body as string)
        return Promise.resolve(
          new Response(
            JSON.stringify({
              connected: true,
              latency_ms: 25,
              diagnostic: null,
              normalized_base_url: capturedPayload?.base_url,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()

    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    const connectInput = container.querySelector('[data-testid="input-connect-timeout"]') as HTMLInputElement
    const testBtn = container.querySelector('[data-testid="btn-test-connection"]') as HTMLButtonElement

    changeInput(baseUrlInput, 'http://docker-host:11434')
    changeInput(connectInput, '8.5')

    await clickButton(testBtn)

    assert.notEqual(capturedPayload, null)
    assert.equal(capturedPayload?.base_url, 'http://docker-host:11434')
    assert.equal(capturedPayload?.connect_timeout_seconds, 8.5)
    assert.equal(capturedPayload?.runtime_type, 'ollama')
    cleanup()
  })

  await t.test('11. Test Connection displays testing state and disables button to prevent duplicate submissions', async () => {
    resetTestEnvironment()
    let resolveTest: ((res: Response) => void) | null = null

    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime/test') && init?.method === 'POST') {
        return new Promise<Response>((resolve) => {
          resolveTest = resolve
        })
      }
      return null
    }

    const { container } = await renderSettingsView()

    const testBtn = container.querySelector('[data-testid="btn-test-connection"]') as HTMLButtonElement

    act(() => {
      fireEvent.click(testBtn)
    })

    assert.ok(testBtn.disabled)
    assert.equal(testBtn.textContent, 'Testing Connection...')

    await act(async () => {
      if (resolveTest) {
        resolveTest(
          new Response(
            JSON.stringify({
              connected: true,
              latency_ms: 10,
              diagnostic: null,
              normalized_base_url: 'http://127.0.0.1:11434',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      await new Promise((r) => setTimeout(r, 20))
    })

    assert.equal(testBtn.disabled, false)
    assert.equal(testBtn.textContent, 'Test Connection')
    cleanup()
  })

  await t.test('12. Test Connection updates connection status, latency, and diagnostics on success', async () => {
    resetTestEnvironment()
    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime/test') && init?.method === 'POST') {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              connected: true,
              latency_ms: 42,
              diagnostic: null,
              normalized_base_url: 'http://127.0.0.1:11434',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()

    await clickButton(container.querySelector('[data-testid="btn-test-connection"]'))

    const banner = container.querySelector('[data-testid="settings-success-banner"]')
    assert.ok(banner?.textContent?.includes('Connection test passed.'))

    const connBadge = container.querySelector('[data-testid="connection-status-badge"]')
    assert.ok(connBadge?.textContent?.includes('CONNECTED'))
    assert.ok(connBadge?.textContent?.includes('42 ms'))
    cleanup()
  })

  await t.test('13. Test Connection handles failure and displays diagnostic message without saving', async () => {
    resetTestEnvironment()
    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime/test') && init?.method === 'POST') {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              connected: false,
              latency_ms: null,
              diagnostic: 'ConnectError: Connection refused [::1]:11434',
              normalized_base_url: 'http://bad-host:11434',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()

    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    changeInput(baseUrlInput, 'http://bad-host:11434')

    await clickButton(container.querySelector('[data-testid="btn-test-connection"]'))

    const errBanner = container.querySelector('[data-testid="settings-error-banner"]')
    assert.ok(errBanner?.textContent?.includes('Connection refused'))

    const connBadge = container.querySelector('[data-testid="connection-status-badge"]')
    assert.ok(connBadge?.textContent?.includes('NOT CONNECTED'))

    const diagBox = container.querySelector('[data-testid="settings-diagnostic-box"]')
    assert.ok(diagBox?.textContent?.includes('ConnectError: Connection refused'))
    cleanup()
  })

  await t.test('14. Test Connection does NOT mark form as saved or change config_source', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    changeInput(baseUrlInput, 'http://test-host:11434')

    await clickButton(container.querySelector('[data-testid="btn-test-connection"]'))

    assert.ok(container.querySelector('[data-testid="settings-success-banner"]'))
    assert.ok(container.querySelector('[data-testid="unsaved-badge"]'))

    const configBadge = container.querySelector('[data-testid="config-source-badge"]')
    assert.ok(configBadge?.textContent?.includes('DEFAULT CONFIG'))

    const saveBtn = container.querySelector('[data-testid="btn-save-settings"]') as HTMLButtonElement
    assert.equal(saveBtn.disabled, false)
    cleanup()
  })

  await t.test('15. Test Connection with normalized URL reconciles form input if returned', async () => {
    resetTestEnvironment()
    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime/test') && init?.method === 'POST') {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              connected: true,
              latency_ms: 11,
              diagnostic: null,
              normalized_base_url: 'http://normalized-host:11434',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()

    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    changeInput(baseUrlInput, 'http://normalized-host:11434/')

    await clickButton(container.querySelector('[data-testid="btn-test-connection"]'))

    assert.equal(baseUrlInput.value, 'http://normalized-host:11434')
    cleanup()
  })

  await t.test('16. Save Configuration sends current form values to PUT /api/settings/runtime', async () => {
    resetTestEnvironment()
    let capturedPutBody: Record<string, unknown> | null = null
    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime') && init?.method === 'PUT') {
        capturedPutBody = JSON.parse(init.body as string)
        return Promise.resolve(
          new Response(
            JSON.stringify({
              runtime_type: 'ollama',
              base_url: capturedPutBody?.base_url,
              connect_timeout_seconds: capturedPutBody?.connect_timeout_seconds,
              request_timeout_seconds: capturedPutBody?.request_timeout_seconds,
              config_source: 'saved',
              connected: true,
              latency_ms: 16,
              diagnostic: null,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()

    changeInput(container.querySelector('[data-testid="input-base-url"]'), 'http://wsl-host:11434')
    changeInput(container.querySelector('[data-testid="input-connect-timeout"]'), '7.5')
    changeInput(container.querySelector('[data-testid="input-request-timeout"]'), '240')

    await clickButton(container.querySelector('[data-testid="btn-save-settings"]'))

    assert.notEqual(capturedPutBody, null)
    assert.equal(capturedPutBody?.base_url, 'http://wsl-host:11434')
    assert.equal(capturedPutBody?.connect_timeout_seconds, 7.5)
    assert.equal(capturedPutBody?.request_timeout_seconds, 240)
    cleanup()
  })

  await t.test('17. Save Configuration displays saving state and disables both buttons during save', async () => {
    resetTestEnvironment()
    let resolveSave: ((res: Response) => void) | null = null

    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime') && init?.method === 'PUT') {
        return new Promise<Response>((resolve) => {
          resolveSave = resolve
        })
      }
      return null
    }

    const { container } = await renderSettingsView()

    changeInput(container.querySelector('[data-testid="input-base-url"]'), 'http://remote:11434')

    const saveBtn = container.querySelector('[data-testid="btn-save-settings"]') as HTMLButtonElement
    const testBtn = container.querySelector('[data-testid="btn-test-connection"]') as HTMLButtonElement

    act(() => {
      fireEvent.click(saveBtn)
    })

    assert.equal(saveBtn.textContent, 'Saving Configuration...')
    assert.ok(saveBtn.disabled)
    assert.ok(testBtn.disabled)

    await act(async () => {
      if (resolveSave) {
        resolveSave(
          new Response(
            JSON.stringify({
              runtime_type: 'ollama',
              base_url: 'http://remote:11434',
              connect_timeout_seconds: 5.0,
              request_timeout_seconds: 180.0,
              config_source: 'saved',
              connected: true,
              latency_ms: 19,
              diagnostic: null,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      await new Promise((r) => setTimeout(r, 20))
    })

    assert.equal(saveBtn.textContent, 'Save Configuration')
    cleanup()
  })

  await t.test('18. Save Configuration updates authoritative state, resets dirty flag, and disables Save button on 200', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    changeInput(container.querySelector('[data-testid="input-base-url"]'), 'http://saved-host:11434')
    assert.ok(container.querySelector('[data-testid="unsaved-badge"]'))

    await clickButton(container.querySelector('[data-testid="btn-save-settings"]'))

    assert.equal(container.querySelector('[data-testid="unsaved-badge"]'), null)

    const saveBtn = container.querySelector('[data-testid="btn-save-settings"]') as HTMLButtonElement
    assert.equal(saveBtn.disabled, true)

    const configBadge = container.querySelector('[data-testid="config-source-badge"]')
    assert.ok(configBadge?.textContent?.includes('SAVED CONFIG'))
    cleanup()
  })

  await t.test('19. Save Configuration displays success message and updates latency and connection status', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    changeInput(container.querySelector('[data-testid="input-base-url"]'), 'http://saved-host:11434')

    await clickButton(container.querySelector('[data-testid="btn-save-settings"]'))

    const banner = container.querySelector('[data-testid="settings-success-banner"]')
    assert.ok(banner?.textContent?.includes('Configuration saved and active.'))

    const connBadge = container.querySelector('[data-testid="connection-status-badge"]')
    assert.ok(connBadge?.textContent?.includes('CONNECTED'))
    assert.ok(connBadge?.textContent?.includes('15 ms'))
    cleanup()
  })

  await t.test('20. Save Configuration handles 502 Bad Gateway / failure: shows error message, leaves form dirty and editable', async () => {
    resetTestEnvironment()
    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime') && init?.method === 'PUT') {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              detail: 'Connection test failed: Connection refused [::1]:11434',
            }),
            { status: 502, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()

    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    changeInput(baseUrlInput, 'http://unreachable-host:11434')

    await clickButton(container.querySelector('[data-testid="btn-save-settings"]'))

    const errBanner = container.querySelector('[data-testid="settings-error-banner"]')
    assert.ok(errBanner?.textContent?.includes('Connection test failed'))

    assert.ok(container.querySelector('[data-testid="unsaved-badge"]'))
    const saveBtn = container.querySelector('[data-testid="btn-save-settings"]') as HTMLButtonElement
    assert.equal(saveBtn.disabled, false)
    assert.equal(baseUrlInput.disabled, false)
    assert.equal(baseUrlInput.value, 'http://unreachable-host:11434')

    const connBadge = container.querySelector('[data-testid="connection-status-badge"]')
    assert.ok(connBadge?.textContent?.includes('NOT CONNECTED'))
    cleanup()
  })

  await t.test('21. Save Configuration invokes onSettingsSaved callback when provided', async () => {
    resetTestEnvironment()
    let callbackCalled = false
    const onSaved = () => {
      callbackCalled = true
    }

    const { container } = await renderSettingsView({ onSettingsSaved: onSaved })

    changeInput(container.querySelector('[data-testid="input-base-url"]'), 'http://callback-host:11434')

    await clickButton(container.querySelector('[data-testid="btn-save-settings"]'))

    assert.equal(callbackCalled, true)
    cleanup()
  })

  await t.test('22. SettingsView renders degraded/error configuration mode correctly without crashing', async () => {
    resetTestEnvironment()
    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime') && (!init || init.method === 'GET')) {
        const errorSettings: RuntimeSettingsResponse = {
          runtime_type: 'ollama',
          base_url: 'http://127.0.0.1:11434',
          connect_timeout_seconds: 5.0,
          request_timeout_seconds: 180.0,
          config_source: 'error',
          connected: false,
          latency_ms: null,
          diagnostic: 'Malformed configuration file: Invalid JSON at line 1 column 1',
        }
        return Promise.resolve(
          new Response(JSON.stringify(errorSettings), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          }),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()

    // 1. Verify error badge is rendered
    const configBadge = container.querySelector('[data-testid="config-source-badge"]')
    assert.equal(configBadge?.textContent?.trim(), 'ERROR CONFIG')
    assert.ok(configBadge?.className.includes('config-badge-error'))

    // 2. Verify degraded configuration mode banner is rendered
    const degradedBanner = container.querySelector('[data-testid="settings-degraded-banner"]')
    assert.ok(degradedBanner)
    assert.ok(degradedBanner.textContent?.includes('Degraded Configuration Mode'))

    // 3. Verify diagnostic box is rendered with error details
    const diagBox = container.querySelector('[data-testid="settings-diagnostic-box"]')
    assert.ok(diagBox)
    assert.ok(diagBox.textContent?.includes('Malformed configuration file'))

    // 4. Form inputs remain interactive and editable
    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    assert.equal(baseUrlInput.disabled, false)
    changeInput(baseUrlInput, 'http://192.168.1.150:11434')

    // 5. Saving valid configuration restores normal 'saved' state
    await clickButton(container.querySelector('[data-testid="btn-save-settings"]'))

    assert.equal(configBadge?.textContent?.trim(), 'SAVED CONFIG')
    assert.ok(configBadge?.className.includes('config-badge-saved'))
    assert.equal(container.querySelector('[data-testid="settings-degraded-banner"]'), null)
    cleanup()
  })

  await t.test('23. Frontend API layer remains backend-mediated after runtime settings save without direct Ollama calls', async () => {
    resetTestEnvironment()
    const requestedUrls: string[] = []

    customFetchHandler = (url, init) => {
      requestedUrls.push(url)

      if (url.includes('/api/settings/runtime') && init?.method === 'PUT') {
        const body = JSON.parse(init.body as string)
        return Promise.resolve(
          new Response(
            JSON.stringify({
              runtime_type: 'ollama',
              base_url: body.base_url,
              connect_timeout_seconds: 5.0,
              request_timeout_seconds: 180.0,
              config_source: 'saved',
              connected: true,
              latency_ms: 8,
              diagnostic: null,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }

      if (url.includes('/api/models')) {
        return Promise.resolve(
          new Response(JSON.stringify({ models: [{ name: 'llama3:8b', size: 4661224676 }] }), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          }),
        )
      }

      if (url.includes('/api/registry/sync')) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              runtime: 'ollama',
              discovered: 1,
              models_created: 0,
              installations_created: 0,
              installations_updated: 1,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }

      if (url.includes('/api/chat')) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              model: 'llama3:8b',
              message: { role: 'assistant', content: 'Response from remote runtime' },
              done: true,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }

      if (url.includes('/api/runtime/status')) {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              runtime: 'ollama',
              status: 'connected',
              model_count: 1,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }

      return null
    }

    const remoteUrl = 'http://remote-gpu-server.lan:11434'

    // 1. Save runtime configuration to remote GPU host
    const saveResult = await saveRuntimeSettings({
      runtime_type: 'ollama',
      base_url: remoteUrl,
      connect_timeout_seconds: 5.0,
      request_timeout_seconds: 180.0,
    })
    assert.equal(saveResult.base_url, remoteUrl)
    assert.equal(saveResult.config_source, 'saved')

    // 2. Perform downstream operations (Model Library, Chat, Statusbar)
    const models = await fetchInstalledModels()
    assert.equal(models.models.length, 1)

    const syncResult = await syncRegistryModels()
    assert.equal(syncResult.discovered, 1)

    const chatResult = await sendChatMessage({
      model: 'llama3:8b',
      message: 'Hello runtime',
    })
    assert.equal(chatResult.message.content, 'Response from remote runtime')

    const status = await fetchRuntimeStatus()
    assert.equal(status.status, 'connected')

    // 3. Verify that every call was routed through relative OpenModelHub /api/... endpoints
    assert.ok(requestedUrls.length >= 5)
    for (const url of requestedUrls) {
      assert.ok(
        url.startsWith('/api/'),
        `Expected relative /api/ endpoint, got: ${url}`,
      )
      assert.equal(
        url.includes(remoteUrl),
        false,
        `Frontend must never directly call Ollama URL: ${url}`,
      )
    }

    cleanup()
  })

  // 24. SettingsView renders dynamic runtime label based on authoritative backend runtime_type
  await t.test('24. SettingsView renders dynamic runtime label based on authoritative backend runtime_type', async () => {
    resetTestEnvironment()
    currentSettings = {
      ...currentSettings,
      runtime_type: 'vllm',
      base_url: 'http://127.0.0.1:8000',
    }

    const { container } = await renderSettingsView()

    const label = container.querySelector('label[for="settings-base-url"]')
    assert.ok(label)
    assert.equal(label.textContent, 'Vllm Base URL')

    const hint = container.querySelector('.settings-card-header p')
    assert.ok(hint)
    assert.ok(hint.textContent?.includes('Configure the local or network Vllm inference endpoint.'))

    cleanup()
  })

  // 25. Runtime selector populated from backend discovery
  await t.test('25. runtime selector populated from backend discovery with formatted labels', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    const select = container.querySelector('[data-testid="select-runtime-type"]') as HTMLSelectElement
    assert.ok(select)
    assert.equal(select.disabled, false)

    const options = Array.from(select.querySelectorAll('option'))
    assert.equal(options.length, 2)
    assert.equal(options[0].value, 'ollama')
    assert.equal(options[0].textContent, 'Ollama')
    assert.equal(options[1].value, 'openai_compatible')
    assert.equal(options[1].textContent, 'OpenAI-Compatible')
    assert.equal(select.value, 'ollama')

    cleanup()
  })

  // 26. Switching from default Ollama URL to OpenAI-Compatible swaps to its default URL
  await t.test('26. switching from default Ollama URL to OpenAI-Compatible swaps to its default URL', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    const select = container.querySelector('[data-testid="select-runtime-type"]') as HTMLSelectElement
    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    assert.equal(baseUrlInput.value, 'http://127.0.0.1:11434')

    changeSelect(select, 'openai_compatible')

    assert.equal(select.value, 'openai_compatible')
    assert.equal(baseUrlInput.value, 'http://127.0.0.1:1234')
    assert.equal(baseUrlInput.placeholder, 'http://127.0.0.1:1234')
    assert.ok(container.querySelector('[data-testid="unsaved-badge"]'))

    const saveBtn = container.querySelector('[data-testid="btn-save-settings"]') as HTMLButtonElement
    assert.equal(saveBtn.disabled, false)

    cleanup()
  })

  // 27. Switching from a custom URL preserves the custom URL
  await t.test('27. switching from a custom URL preserves the custom URL', async () => {
    resetTestEnvironment()
    const { container } = await renderSettingsView()

    const select = container.querySelector('[data-testid="select-runtime-type"]') as HTMLSelectElement
    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement

    const customUrl = 'http://192.168.1.10:11434'
    changeInput(baseUrlInput, customUrl)
    assert.equal(baseUrlInput.value, customUrl)

    changeSelect(select, 'openai_compatible')

    assert.equal(select.value, 'openai_compatible')
    assert.equal(baseUrlInput.value, customUrl)

    cleanup()
  })

  // 28. Test Connection sends selected draft runtime type and does not switch active runtime
  await t.test('28. Test Connection sends selected draft runtime type without persisting active runtime', async () => {
    resetTestEnvironment()
    let lastTestPayload: Record<string, unknown> | null = null

    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime/test') && init?.method === 'POST') {
        lastTestPayload = JSON.parse(init.body as string)
        return Promise.resolve(
          new Response(
            JSON.stringify({
              connected: true,
              latency_ms: 22,
              diagnostic: null,
              normalized_base_url: lastTestPayload?.base_url,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()
    const select = container.querySelector('[data-testid="select-runtime-type"]') as HTMLSelectElement
    changeSelect(select, 'openai_compatible')

    await clickButton(container.querySelector('[data-testid="btn-test-connection"]'))

    assert.ok(lastTestPayload)
    assert.equal((lastTestPayload as Record<string, unknown>).runtime_type, 'openai_compatible')
    assert.equal((lastTestPayload as Record<string, unknown>).base_url, 'http://127.0.0.1:1234')

    // Connection success banner displayed
    assert.ok(container.querySelector('[data-testid="settings-success-banner"]'))
    // Form still unsaved
    assert.ok(container.querySelector('[data-testid="unsaved-badge"]'))
    const configBadge = container.querySelector('[data-testid="config-source-badge"]')
    assert.ok(configBadge?.textContent?.includes('DEFAULT CONFIG'))

    cleanup()
  })

  // 29. Save Configuration sends selected runtime type and refreshes settings and onSettingsSaved
  await t.test('29. Save Configuration sends selected runtime type and refreshes settings and calls onSettingsSaved', async () => {
    resetTestEnvironment()
    let lastSavePayload: Record<string, unknown> | null = null
    let onSettingsSavedCalled = false

    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime') && init?.method === 'PUT') {
        lastSavePayload = JSON.parse(init.body as string)
        currentSettings = {
          runtime_type: (lastSavePayload?.runtime_type as string) || 'openai_compatible',
          base_url: (lastSavePayload?.base_url as string) || 'http://127.0.0.1:1234',
          connect_timeout_seconds: 5.0,
          request_timeout_seconds: 180.0,
          config_source: 'saved',
          connected: true,
          latency_ms: 9,
          diagnostic: null,
          supported_runtimes: currentSettings.supported_runtimes,
        }
        return Promise.resolve(
          new Response(JSON.stringify(currentSettings), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          }),
        )
      }
      return null
    }

    const { container } = await renderSettingsView({
      onSettingsSaved: () => {
        onSettingsSavedCalled = true
      },
    })

    const select = container.querySelector('[data-testid="select-runtime-type"]') as HTMLSelectElement
    changeSelect(select, 'openai_compatible')

    await clickButton(container.querySelector('[data-testid="btn-save-settings"]'))

    assert.ok(lastSavePayload)
    assert.equal((lastSavePayload as Record<string, unknown>).runtime_type, 'openai_compatible')
    assert.equal((lastSavePayload as Record<string, unknown>).base_url, 'http://127.0.0.1:1234')
    assert.equal(onSettingsSavedCalled, true)

    assert.ok(container.querySelector('[data-testid="settings-success-banner"]'))
    assert.equal(container.querySelector('[data-testid="unsaved-badge"]'), null)

    cleanup()
  })

  // 30. Unknown or degraded discovery response does not crash and defaults conservatively
  await t.test('30. unknown or degraded discovery response does not crash and defaults conservatively', async () => {
    resetTestEnvironment()
    currentSettings = {
      runtime_type: 'custom_engine',
      base_url: 'http://127.0.0.1:9090',
      connect_timeout_seconds: 5.0,
      request_timeout_seconds: 180.0,
      config_source: 'saved',
      connected: true,
      latency_ms: 12,
      diagnostic: null,
      supported_runtimes: undefined,
    }

    const { container } = await renderSettingsView()

    const select = container.querySelector('[data-testid="select-runtime-type"]') as HTMLSelectElement
    assert.ok(select)
    const options = Array.from(select.querySelectorAll('option'))
    assert.equal(options.length, 1)
    assert.equal(options[0].value, 'custom_engine')
    assert.equal(options[0].textContent, 'Custom_engine')

    cleanup()
  })

  // 31. Local runtime classification displays informational badge without trusted/secure claims
  await t.test('31. local runtime classification renders Local Runtime badge without security overclaim', async () => {
    resetTestEnvironment()
    currentSettings = {
      ...currentSettings,
      base_url: 'http://127.0.0.1:11434',
      destination_class: 'local',
    }

    const { container } = await renderSettingsView()
    const badge = container.querySelector('[data-testid="destination-class-badge"]')
    assert.ok(badge)
    assert.equal(badge.textContent, 'Local Runtime')
    assert.equal(badge.textContent?.toLowerCase().includes('secure'), false)
    assert.equal(badge.textContent?.toLowerCase().includes('trusted'), false)
    assert.equal(container.querySelector('[data-testid="unencrypted-remote-warning"]'), null)

    cleanup()
  })

  // 32. Private-network classification displays Local Network badge
  await t.test('32. private_network classification renders Local Network badge', async () => {
    resetTestEnvironment()
    currentSettings = {
      ...currentSettings,
      base_url: 'http://192.168.1.50:11434',
      destination_class: 'private_network',
    }

    const { container } = await renderSettingsView()
    const badge = container.querySelector('[data-testid="destination-class-badge"]')
    assert.ok(badge)
    assert.equal(badge.textContent, 'Local Network')
    assert.equal(container.querySelector('[data-testid="unencrypted-remote-warning"]'), null)

    cleanup()
  })

  // 33. Remote runtime classification displays Remote Runtime badge
  await t.test('33. public_remote classification renders Remote Runtime badge', async () => {
    resetTestEnvironment()
    currentSettings = {
      ...currentSettings,
      runtime_type: 'openai_compatible',
      base_url: 'https://api.example.com/v1',
      destination_class: 'public_remote',
    }

    const { container } = await renderSettingsView()
    const badge = container.querySelector('[data-testid="destination-class-badge"]')
    assert.ok(badge)
    assert.equal(badge.textContent, 'Remote Runtime')

    cleanup()
  })

  // 34. Missing or null classification handled safely without defaulting to Local Runtime
  await t.test('34. missing or null classification renders no badge and does not default to local', async () => {
    resetTestEnvironment()
    currentSettings = {
      ...currentSettings,
      base_url: 'http://custom-host:11434',
      destination_class: null,
    }

    const { container } = await renderSettingsView()
    assert.equal(container.querySelector('[data-testid="destination-class-badge"]'), null)
    assert.equal(container.querySelector('[data-testid="unencrypted-remote-warning"]'), null)

    cleanup()
  })

  // 35. Classification invalidated when editing base URL or runtime type
  await t.test('35. editing base URL or runtime type invalidates stale classification until revalidated', async () => {
    resetTestEnvironment()
    currentSettings = {
      ...currentSettings,
      base_url: 'http://127.0.0.1:11434',
      destination_class: 'local',
    }

    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime/test') && init?.method === 'POST') {
        const body = JSON.parse(init.body as string)
        return Promise.resolve(
          new Response(
            JSON.stringify({
              connected: true,
              latency_ms: 19,
              diagnostic: null,
              normalized_base_url: body.base_url,
              destination_class: 'private_network',
              error_code: null,
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()
    assert.equal(
      container.querySelector('[data-testid="destination-class-badge"]')?.textContent,
      'Local Runtime',
    )

    // Edit Base URL -> classification must disappear immediately
    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    changeInput(baseUrlInput, 'http://192.168.1.99:11434')
    assert.equal(container.querySelector('[data-testid="destination-class-badge"]'), null)

    // Test Connection revalidates and displays new classification
    await clickButton(container.querySelector('[data-testid="btn-test-connection"]'))
    assert.equal(
      container.querySelector('[data-testid="destination-class-badge"]')?.textContent,
      'Local Network',
    )

    // Switching runtime type also invalidates classification
    const select = container.querySelector('[data-testid="select-runtime-type"]') as HTMLSelectElement
    changeSelect(select, 'openai_compatible')
    assert.equal(container.querySelector('[data-testid="destination-class-badge"]'), null)

    cleanup()
  })

  // 36. Public HTTP warning displayed when public_remote uses http://
  await t.test('36. public HTTP runtime displays unencrypted HTTP warning without blocking', async () => {
    resetTestEnvironment()
    currentSettings = {
      ...currentSettings,
      runtime_type: 'openai_compatible',
      base_url: 'http://93.184.216.34:8000',
      destination_class: 'public_remote',
    }

    const { container } = await renderSettingsView()
    const badge = container.querySelector('[data-testid="destination-class-badge"]')
    assert.equal(badge?.textContent, 'Remote Runtime')

    const warning = container.querySelector('[data-testid="unencrypted-remote-warning"]')
    assert.ok(warning)
    assert.ok(
      warning.textContent?.includes(
        'Warning: This remote runtime connection uses unencrypted HTTP. Requests and responses may be exposed in transit.',
      ),
    )

    // Controls remain interactive (frontend does not block)
    const testBtn = container.querySelector('[data-testid="btn-test-connection"]') as HTMLButtonElement
    assert.equal(testBtn.disabled, false)

    cleanup()
  })

  // 37. Public HTTPS does NOT trigger unencrypted-HTTP warning
  await t.test('37. public HTTPS runtime does not trigger unencrypted-HTTP warning', async () => {
    resetTestEnvironment()
    currentSettings = {
      ...currentSettings,
      runtime_type: 'openai_compatible',
      base_url: 'https://api.openai.com/v1',
      destination_class: 'public_remote',
    }

    const { container } = await renderSettingsView()
    const badge = container.querySelector('[data-testid="destination-class-badge"]')
    assert.equal(badge?.textContent, 'Remote Runtime')
    assert.equal(container.querySelector('[data-testid="unencrypted-remote-warning"]'), null)

    cleanup()
  })

  // 38. Blocked destination diagnostic renders security message and clears classification badge
  await t.test('38. blocked_destination test error displays security policy message and no safe badge', async () => {
    resetTestEnvironment()
    currentSettings = {
      ...currentSettings,
      base_url: 'http://127.0.0.1:11434',
      destination_class: 'local',
    }

    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime/test') && init?.method === 'POST') {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              connected: false,
              latency_ms: null,
              diagnostic: "Destination blocked by security policy: IPv4 link-local/metadata address (169.254.169.254) is prohibited.",
              normalized_base_url: 'http://169.254.169.254',
              destination_class: null,
              error_code: 'blocked_destination',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()
    changeInput(container.querySelector('[data-testid="input-base-url"]'), 'http://169.254.169.254')
    await clickButton(container.querySelector('[data-testid="btn-test-connection"]'))

    assert.equal(container.querySelector('[data-testid="destination-class-badge"]'), null)
    const errBanner = container.querySelector('[data-testid="settings-error-banner"]')
    assert.ok(errBanner)
    assert.ok(
      errBanner.textContent?.includes(
        "Connection blocked: This endpoint is restricted by OpenModelHub's runtime security policy.",
      ),
    )

    const diagBox = container.querySelector('[data-testid="settings-diagnostic-box"]')
    assert.ok(diagBox)
    assert.ok(diagBox.textContent?.includes('169.254.169.254'))

    cleanup()
  })

  // 39. DNS resolution diagnostic renders resolution error rather than blocked warning
  await t.test('39. resolution_error test result displays DNS diagnostic without blocked warning', async () => {
    resetTestEnvironment()
    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime/test') && init?.method === 'POST') {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              connected: false,
              latency_ms: null,
              diagnostic: "Could not resolve host: Could not resolve hostname 'missing.invalid'",
              normalized_base_url: 'http://missing.invalid:11434',
              destination_class: null,
              error_code: 'resolution_error',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()
    changeInput(container.querySelector('[data-testid="input-base-url"]'), 'http://missing.invalid:11434')
    await clickButton(container.querySelector('[data-testid="btn-test-connection"]'))

    assert.equal(container.querySelector('[data-testid="destination-class-badge"]'), null)
    const errBanner = container.querySelector('[data-testid="settings-error-banner"]')
    assert.ok(errBanner)
    assert.ok(errBanner.textContent?.includes('DNS resolution failed'))
    assert.equal(errBanner.textContent?.toLowerCase().includes('blocked'), false)

    const diagBox = container.querySelector('[data-testid="settings-diagnostic-box"]')
    assert.ok(diagBox)
    assert.ok(diagBox.textContent?.includes('missing.invalid'))

    cleanup()
  })

  // 40. Rejected Save (422) preserves draft, runtime selection, and does not refresh active state
  await t.test('40. HTTP 422 Save error preserves unsaved draft and runtime without calling onSettingsSaved', async () => {
    resetTestEnvironment()
    let onSettingsSavedCalled = false

    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime') && init?.method === 'PUT') {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              detail: [
                {
                  loc: ['body', 'base_url'],
                  msg: 'Value error, URL port must be an integer between 1 and 65535.',
                  type: 'value_error',
                },
              ],
            }),
            { status: 422, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      return null
    }

    const { container } = await renderSettingsView({
      onSettingsSaved: () => {
        onSettingsSavedCalled = true
      },
    })

    const select = container.querySelector('[data-testid="select-runtime-type"]') as HTMLSelectElement
    const baseUrlInput = container.querySelector('[data-testid="input-base-url"]') as HTMLInputElement
    changeSelect(select, 'openai_compatible')
    changeInput(baseUrlInput, 'http://localhost:0')

    await clickButton(container.querySelector('[data-testid="btn-save-settings"]'))

    assert.equal(onSettingsSavedCalled, false)
    assert.equal(container.querySelector('[data-testid="settings-success-banner"]'), null)
    assert.ok(container.querySelector('[data-testid="unsaved-badge"]'))
    assert.equal(select.value, 'openai_compatible')
    assert.equal(baseUrlInput.value, 'http://localhost:0')
    assert.equal(container.querySelector('[data-testid="destination-class-badge"]'), null)

    const errBanner = container.querySelector('[data-testid="settings-error-banner"]')
    assert.ok(errBanner)
    assert.ok(errBanner.textContent?.includes('URL port must be an integer between 1 and 65535'))

    cleanup()
  })

  // 41. Successful Save clears dirty state, updates classification, and calls onSettingsSaved
  await t.test('41. successful Save updates destination classification and clears dirty state', async () => {
    resetTestEnvironment()
    let onSettingsSavedCalled = false

    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime') && init?.method === 'PUT') {
        const body = JSON.parse(init.body as string)
        currentSettings = {
          runtime_type: body.runtime_type,
          base_url: body.base_url,
          connect_timeout_seconds: body.connect_timeout_seconds,
          request_timeout_seconds: body.request_timeout_seconds,
          config_source: 'saved',
          connected: true,
          latency_ms: 8,
          diagnostic: null,
          destination_class: 'private_network',
          supported_runtimes: currentSettings.supported_runtimes,
        }
        return Promise.resolve(
          new Response(JSON.stringify(currentSettings), {
            status: 200,
            headers: { 'Content-Type': 'application/json' },
          }),
        )
      }
      return null
    }

    const { container } = await renderSettingsView({
      onSettingsSaved: () => {
        onSettingsSavedCalled = true
      },
    })

    changeInput(container.querySelector('[data-testid="input-base-url"]'), 'http://192.168.1.40:11434')
    await clickButton(container.querySelector('[data-testid="btn-save-settings"]'))

    assert.equal(onSettingsSavedCalled, true)
    assert.ok(container.querySelector('[data-testid="settings-success-banner"]'))
    assert.equal(container.querySelector('[data-testid="unsaved-badge"]'), null)
    assert.equal(
      container.querySelector('[data-testid="destination-class-badge"]')?.textContent,
      'Local Network',
    )

    cleanup()
  })

  // 42. Older API responses without destination_class or error_code remain compatible
  await t.test('42. older API responses omitting destination_class and error_code remain compatible', async () => {
    resetTestEnvironment()
    currentSettings = {
      runtime_type: 'ollama',
      base_url: 'http://127.0.0.1:11434',
      connect_timeout_seconds: 5.0,
      request_timeout_seconds: 180.0,
      config_source: 'saved',
      connected: true,
      latency_ms: 10,
      diagnostic: null,
      supported_runtimes: [{ runtime_type: 'ollama', default_base_url: 'http://127.0.0.1:11434' }],
    }

    customFetchHandler = (url, init) => {
      if (url.includes('/api/settings/runtime/test') && init?.method === 'POST') {
        return Promise.resolve(
          new Response(
            JSON.stringify({
              connected: false,
              latency_ms: null,
              diagnostic: 'Legacy unreachable message',
              normalized_base_url: 'http://127.0.0.1:11434',
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } },
          ),
        )
      }
      return null
    }

    const { container } = await renderSettingsView()
    assert.equal(container.querySelector('[data-testid="destination-class-badge"]'), null)

    await clickButton(container.querySelector('[data-testid="btn-test-connection"]'))
    assert.equal(container.querySelector('[data-testid="destination-class-badge"]'), null)
    const errBanner = container.querySelector('[data-testid="settings-error-banner"]')
    assert.ok(errBanner?.textContent?.includes('Legacy unreachable message'))

    cleanup()
  })
})
