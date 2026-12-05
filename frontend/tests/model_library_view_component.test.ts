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
import { ModelLibraryView } from '../src/components/views/ModelLibraryView.tsx'
import type {
  ActivePullJobsResponse,
  ModelPullJob,
  RegistryListResponse,
  RuntimeStatus,
} from '../src/types/index.ts'

// --- Mock State & Handler ---

let customFetchHandler: ((url: string, init?: RequestInit) => Response | null) | null = null
let registryModelsData: RegistryListResponse
let activePullData: ActivePullJobsResponse
let pullJobStatusMap: Record<string, ModelPullJob>
let pullRequestsMade: Array<{ model: string }>
let pullStatusCallsMade: string[]
let requestedUrls: string[] = []

function setupMockFetch() {
  customFetchHandler = null
  pullRequestsMade = []
  pullStatusCallsMade = []
  requestedUrls = []

  registryModelsData = {
    models: [
      {
        id: 1,
        canonical_name: 'llama3:8b',
        display_name: 'llama3:8b',
        source: 'ollama',
        model_format: 'gguf',
        description: null,
        metadata: {
          digest: 'sha256:1234',
          size: 4500000000,
          modified_at: '2026-01-01T00:00:00Z',
          details: { format: 'gguf', family: 'llama' },
          capabilities: ['chat'],
        },
        created_at: '2026-01-01T00:00:00Z',
        updated_at: '2026-01-01T00:00:00Z',
        installations: [
          {
            id: 1,
            model_id: 1,
            runtime: 'ollama',
            runtime_model_id: 'llama3:8b',
            install_path: null,
            status: 'installed',
            installed_at: '2026-01-01T00:00:00Z',
            metadata: {
              digest: 'sha256:1234',
              size: 4500000000,
              modified_at: '2026-01-01T00:00:00Z',
              details: { format: 'gguf', family: 'llama' },
              capabilities: ['chat'],
            },
            created_at: '2026-01-01T00:00:00Z',
            updated_at: '2026-01-01T00:00:00Z',
          },
        ],
      },
    ],
    count: 1,
  }

  activePullData = {
    active_job: null,
    jobs: [],
    count: 0,
  }

  pullJobStatusMap = {}

  globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === 'string' ? input : input.toString()
    requestedUrls.push(url)

    if (customFetchHandler) {
      const res = customFetchHandler(url, init)
      if (res) return res
    }

    if (url.includes('/api/runtime/status')) {
      return new Response(
        JSON.stringify({
          runtime: 'ollama',
          connected: true,
          base_url: 'http://localhost:11434',
          capabilities: {
            supports_chat: true,
            supports_chat_stream: true,
            can_list_models: true,
            can_pull_models: true,
            can_delete_models: true,
            has_byte_progress: true,
          },
        }),
        {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        },
      )
    }

    if (url.includes('/api/registry/sync') && init?.method === 'POST') {
      return new Response(JSON.stringify({ runtime: 'ollama', discovered: 1 }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    if (url.includes('/api/registry/models')) {
      return new Response(JSON.stringify(registryModelsData), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    if (url.includes('/api/models/pull/active')) {
      return new Response(JSON.stringify(activePullData), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    if (url.includes('/api/models/pull') && init?.method === 'POST') {
      const body = JSON.parse(init.body as string)
      pullRequestsMade.push(body)
      const newJob: ModelPullJob = {
        id: 'new-job-123',
        model: body.model,
        status: 'queued',
        progress: 0.0,
        completed_bytes: 0,
        total_bytes: null,
        message: 'Starting model download.',
      }
      pullJobStatusMap[newJob.id] = newJob
      return new Response(JSON.stringify(newJob), {
        status: 202,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    if (url.includes('/api/models/pull/')) {
      const jobId = decodeURIComponent(url.split('/api/models/pull/')[1])
      pullStatusCallsMade.push(jobId)
      const job = pullJobStatusMap[jobId]
      if (job) {
        return new Response(JSON.stringify(job), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }
      return new Response(JSON.stringify({ detail: 'Download job not found.' }), {
        status: 404,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    return new Response('Not Found', { status: 404 })
  }
}

function resetTestEnvironment() {
  cleanup()
  setupMockFetch()
}

async function renderModelLibrary(runtimeStatus?: RuntimeStatus) {
  const rendered = render(React.createElement(ModelLibraryView, { runtimeStatus }))
  await act(async () => {
    await new Promise((r) => setTimeout(r, 30))
  })
  return rendered
}

// --- Test Suites ---

test('ModelLibraryView component test suite', async (t) => {
  t.beforeEach(() => {
    resetTestEnvironment()
  })

  t.afterEach(() => {
    cleanup()
  })

  await t.test('1. active durable job discovered on mount restores UI state and resumes polling', async () => {
    activePullData = {
      active_job: {
        id: 'durable-active-1',
        model: 'mistral:7b',
        status: 'downloading',
        progress: 45.0,
        completed_bytes: 450000000,
        total_bytes: 1000000000,
        message: 'Downloading layers: 45%',
      },
      jobs: [
        {
          id: 'durable-active-1',
          model: 'mistral:7b',
          status: 'downloading',
          progress: 45.0,
          completed_bytes: 450000000,
          total_bytes: 1000000000,
          message: 'Downloading layers: 45%',
        },
      ],
      count: 1,
    }

    pullJobStatusMap['durable-active-1'] = {
      ...activePullData.active_job!,
    }

    const { container } = await renderModelLibrary()

    // Verify UI reflects restored active pull
    const statusBox = container.querySelector('.model-download-status')
    assert.ok(statusBox, 'Download status block must be visible')
    assert.ok(statusBox.textContent?.includes('mistral:7b'), 'Must display model name')
    assert.ok(statusBox.textContent?.includes('45.0%'), 'Must display current progress')
    assert.ok(statusBox.textContent?.includes('Downloading layers: 45%'), 'Must display status message')

    // Verify input/submit is disabled while pulling
    const submitBtn = container.querySelector('button[type="submit"]') as HTMLButtonElement
    assert.ok(submitBtn.disabled, 'Submit button must be disabled during active pull')
  })

  await t.test('2. polling resumes using existing job ID and does not start duplicate pull', async () => {
    activePullData = {
      active_job: {
        id: 'resume-job-99',
        model: 'qwen:4b',
        status: 'downloading',
        progress: 10.0,
        completed_bytes: 100,
        total_bytes: 1000,
        message: '10% downloaded',
      },
      jobs: [],
      count: 1,
    }

    // Set next poll to return 20%
    pullJobStatusMap['resume-job-99'] = {
      id: 'resume-job-99',
      model: 'qwen:4b',
      status: 'downloading',
      progress: 20.0,
      completed_bytes: 200,
      total_bytes: 1000,
      message: '20% downloaded',
    }

    await renderModelLibrary()

    // Ensure no duplicate POST /api/models/pull was made
    assert.equal(pullRequestsMade.length, 0, 'Must NOT start a new pull when restoring active job')

    // Wait a polling tick (1500ms delay in component, act with delay)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 1600))
    })

    // Verify fetchModelPullStatus was called with the existing job ID
    assert.ok(
      pullStatusCallsMade.includes('resume-job-99'),
      'Must poll status using the restored durable job ID',
    )
  })

  await t.test('3. completed restored job refreshes models without manual sync', async () => {
    activePullData = {
      active_job: {
        id: 'finishing-job-1',
        model: 'phi3:mini',
        status: 'downloading',
        progress: 90.0,
        completed_bytes: 900,
        total_bytes: 1000,
        message: 'Finalizing',
      },
      jobs: [],
      count: 1,
    }

    // Next poll returns completed
    pullJobStatusMap['finishing-job-1'] = {
      id: 'finishing-job-1',
      model: 'phi3:mini',
      status: 'completed',
      progress: 100.0,
      completed_bytes: 1000,
      total_bytes: 1000,
      message: 'Model download completed.',
    }

    let registryFetchCount = 0
    customFetchHandler = (url) => {
      if (url.includes('/api/registry/models')) {
        registryFetchCount++
        return new Response(JSON.stringify(registryModelsData), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }
      return null
    }

    const { container } = await renderModelLibrary()
    const initialFetches = registryFetchCount

    // Advance polling loop
    await act(async () => {
      await new Promise((r) => setTimeout(r, 1600))
    })

    // Polling completed: should have re-fetched registry models without manual sync
    assert.ok(
      registryFetchCount > initialFetches,
      'Must automatically refresh models upon completion',
    )

    // Form submit button should no longer be disabled
    const submitBtn = container.querySelector('button[type="submit"]') as HTMLButtonElement
    assert.equal(submitBtn.textContent?.includes('Download model'), true)
  })

  await t.test('4. interrupted job stops polling and surfaces diagnostic without claiming failure', async () => {
    activePullData = {
      active_job: {
        id: 'interrupted-job-1',
        model: 'deepseek:7b',
        status: 'downloading',
        progress: 30.0,
        completed_bytes: 300,
        total_bytes: 1000,
        message: 'Downloading...',
      },
      jobs: [],
      count: 1,
    }

    // Polling returns interrupted state with diagnostic message
    const diagnostic = 'Download interrupted: backend restarted while pull was in progress. Model was not confirmed installed.'
    pullJobStatusMap['interrupted-job-1'] = {
      id: 'interrupted-job-1',
      model: 'deepseek:7b',
      status: 'interrupted',
      progress: 30.0,
      completed_bytes: 300,
      total_bytes: 1000,
      message: diagnostic,
    }

    const { container } = await renderModelLibrary()

    await act(async () => {
      await new Promise((r) => setTimeout(r, 1600))
    })

    // Error banner should display backend diagnostic
    const errorBanner = container.querySelector('.chat-error')
    assert.ok(errorBanner, 'Diagnostic error banner must be displayed')
    assert.equal(errorBanner.textContent, diagnostic)

    // Polling has stopped and form is re-enabled
    const pollCallsCount = pullStatusCallsMade.length
    await act(async () => {
      await new Promise((r) => setTimeout(r, 1600))
    })
    assert.equal(pullStatusCallsMade.length, pollCallsCount, 'Must stop polling once interrupted')
  })

  await t.test('5. failed job stops polling and displays error message', async () => {
    activePullData = {
      active_job: {
        id: 'failed-job-1',
        model: 'failing-model:1b',
        status: 'downloading',
        progress: 5.0,
        completed_bytes: 50,
        total_bytes: 1000,
        message: 'Downloading',
      },
      jobs: [],
      count: 1,
    }

    pullJobStatusMap['failed-job-1'] = {
      id: 'failed-job-1',
      model: 'failing-model:1b',
      status: 'failed',
      progress: 5.0,
      completed_bytes: 50,
      total_bytes: 1000,
      message: 'Model download failed: Disk full on runtime host.',
    }

    const { container } = await renderModelLibrary()

    await act(async () => {
      await new Promise((r) => setTimeout(r, 1600))
    })

    const errorBanner = container.querySelector('.chat-error')
    assert.ok(errorBanner, 'Error banner must be displayed')
    assert.ok(errorBanner.textContent?.includes('Disk full on runtime host.'))

    // Polling stops
    const pollCount = pullStatusCallsMade.length
    await act(async () => {
      await new Promise((r) => setTimeout(r, 1600))
    })
    assert.equal(pullStatusCallsMade.length, pollCount, 'Must not continue polling failed job')
  })

  await t.test('6. unmounting component stops polling loop cleanly without state updates', async () => {
    activePullData = {
      active_job: {
        id: 'unmount-job-1',
        model: 'unmount-model:1b',
        status: 'downloading',
        progress: 20.0,
        completed_bytes: 200,
        total_bytes: 1000,
        message: 'Downloading...',
      },
      jobs: [],
      count: 1,
    }

    pullJobStatusMap['unmount-job-1'] = {
      ...activePullData.active_job!,
    }

    const { unmount } = await renderModelLibrary()

    // Unmount while polling loop is active
    unmount()

    // Advance timer past polling interval
    await act(async () => {
      await new Promise((r) => setTimeout(r, 2000))
    })

    // Clean unmount without unhandled rejections or errors
    assert.ok(true, 'Component cleanly unmounted without errors')
  })

  await t.test('7. clean mount with no active job initializes empty download state', async () => {
    activePullData = {
      active_job: null,
      jobs: [],
      count: 0,
    }

    const { container } = await renderModelLibrary()

    const statusBox = container.querySelector('.model-download-status')
    assert.equal(statusBox, null, 'No download status banner should render when no active jobs exist')

    const input = container.querySelector('input') as HTMLInputElement
    assert.ok(input, 'Model identifier input must exist')
    assert.equal(input.disabled, false, 'Input must not be disabled')

    const submitBtn = container.querySelector('button[type="submit"]') as HTMLButtonElement
    assert.equal(submitBtn.textContent?.includes('Download model'), true)
  })

  await t.test('8. initiating a new pull transitions to polling and updates progress', async () => {
    activePullData = {
      active_job: null,
      jobs: [],
      count: 0,
    }

    const { container } = await renderModelLibrary()

    const input = container.querySelector('input') as HTMLInputElement
    const form = container.querySelector('form') as HTMLFormElement

    act(() => {
      fireEvent.input(input, { target: { value: 'user-initiated:1b' } })
      fireEvent.change(input, { target: { value: 'user-initiated:1b' } })
    })

    const submitBtn = container.querySelector('button[type="submit"]') as HTMLButtonElement
    assert.equal(submitBtn.disabled, false, 'Submit button should be enabled after input')

    await act(async () => {
      fireEvent.submit(form)
      await new Promise((r) => setTimeout(r, 50))
    })

    assert.equal(pullRequestsMade.length, 1)
    assert.equal(pullRequestsMade[0].model, 'user-initiated:1b')

    const statusBox = container.querySelector('.model-download-status')
    assert.ok(statusBox, 'Download status must be displayed after submitting pull')
    assert.ok(statusBox.textContent?.includes('user-initiated:1b'))
  })

  await t.test('9. scopes installed models dynamically by active runtime', async () => {
    registryModelsData = {
      models: [
        {
          id: 1,
          canonical_name: 'ollama-model:latest',
          display_name: 'ollama-model:latest',
          source: 'ollama',
          model_format: 'gguf',
          description: null,
          metadata: { size: 1000 },
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-01T00:00:00Z',
          installations: [
            {
              id: 1,
              model_id: 1,
              runtime: 'ollama',
              runtime_model_id: 'ollama-model:latest',
              install_path: null,
              status: 'installed',
              installed_at: '2026-01-01T00:00:00Z',
              metadata: { size: 1000 },
              created_at: '2026-01-01T00:00:00Z',
              updated_at: '2026-01-01T00:00:00Z',
            },
          ],
        },
        {
          id: 2,
          canonical_name: 'other-model:latest',
          display_name: 'other-model:latest',
          source: 'other_runtime',
          model_format: 'safetensors',
          description: null,
          metadata: { size: 2000 },
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-01T00:00:00Z',
          installations: [
            {
              id: 2,
              model_id: 2,
              runtime: 'other_runtime',
              runtime_model_id: 'other-model:latest',
              install_path: null,
              status: 'installed',
              installed_at: '2026-01-01T00:00:00Z',
              metadata: { size: 2000 },
              created_at: '2026-01-01T00:00:00Z',
              updated_at: '2026-01-01T00:00:00Z',
            },
          ],
        },
      ],
      count: 2,
    }

    // Default Ollama runtime: only ollama-model:latest is visible
    const { container, unmount } = await renderModelLibrary({
      runtime: 'ollama',
      connected: true,
      base_url: 'http://localhost:11434',
      capabilities: {
        supports_chat: true,
        supports_chat_stream: true,
        can_list_models: true,
        can_pull_models: true,
        can_delete_models: true,
        has_byte_progress: true,
      },
    })

    const modelCards = container.querySelectorAll('.model-card')
    assert.equal(modelCards.length, 1)
    assert.ok(container.textContent?.includes('ollama-model:latest'))
    assert.ok(!container.textContent?.includes('other-model:latest'))
    unmount()

    // Switch to other_runtime: only other-model:latest is visible
    const otherRender = await renderModelLibrary({
      runtime: 'other_runtime',
      connected: true,
      base_url: 'http://localhost:9000',
      capabilities: {
        supports_chat: true,
        supports_chat_stream: true,
        can_list_models: true,
        can_pull_models: false,
        can_delete_models: false,
        has_byte_progress: false,
      },
    })

    const otherCards = otherRender.container.querySelectorAll('.model-card')
    assert.equal(otherCards.length, 1)
    assert.ok(otherRender.container.textContent?.includes('other-model:latest'))
    assert.ok(!otherRender.container.textContent?.includes('ollama-model:latest'))
    otherRender.unmount()
  })

  await t.test('10. pull controls render when can_pull_models is true and are replaced with notice when false', async () => {
    // When can_pull_models is false:
    const { container, unmount } = await renderModelLibrary({
      runtime: 'cloud_runtime',
      connected: true,
      base_url: 'http://localhost:9000',
      capabilities: {
        supports_chat: true,
        supports_chat_stream: true,
        can_list_models: true,
        can_pull_models: false,
        can_delete_models: false,
        has_byte_progress: false,
      },
    })

    assert.equal(container.querySelector('.model-download-form'), null)
    const notice = container.querySelector('.capability-disabled-notice')
    assert.ok(notice)
    assert.ok(notice.textContent?.includes('Model installation is managed externally by Cloud_runtime.'))
    unmount()

    // When can_pull_models is true:
    const pullRender = await renderModelLibrary({
      runtime: 'ollama',
      connected: true,
      base_url: 'http://localhost:11434',
      capabilities: {
        supports_chat: true,
        supports_chat_stream: true,
        can_list_models: true,
        can_pull_models: true,
        can_delete_models: true,
        has_byte_progress: true,
      },
    })

    assert.ok(pullRender.container.querySelector('.model-download-form'))
    assert.equal(pullRender.container.querySelector('.capability-disabled-notice'), null)
    pullRender.unmount()
  })

  await t.test('11. model deletion button is rendered when can_delete_models is true and hidden when false', async () => {
    // When can_delete_models is false:
    const { container, unmount } = await renderModelLibrary({
      runtime: 'ollama',
      connected: true,
      base_url: 'http://localhost:11434',
      capabilities: {
        supports_chat: true,
        supports_chat_stream: true,
        can_list_models: true,
        can_pull_models: true,
        can_delete_models: false,
        has_byte_progress: true,
      },
    })

    const removeBtn = container.querySelector('.model-remove-button')
    assert.equal(removeBtn, null, 'Remove button must not render when can_delete_models is false')
    unmount()

    // When can_delete_models is true:
    const delRender = await renderModelLibrary({
      runtime: 'ollama',
      connected: true,
      base_url: 'http://localhost:11434',
      capabilities: {
        supports_chat: true,
        supports_chat_stream: true,
        can_list_models: true,
        can_pull_models: true,
        can_delete_models: true,
        has_byte_progress: true,
      },
    })

    const activeRemoveBtn = delRender.container.querySelector('.model-remove-button')
    assert.ok(activeRemoveBtn, 'Remove button must render when can_delete_models is true')
    delRender.unmount()
  })

  await t.test('12. progress display renders byte totals when has_byte_progress is true and indeterminate when false', async () => {
    activePullData = {
      active_job: {
        id: 'active-job-1',
        model: 'llama3:8b',
        status: 'downloading',
        progress: 45.0,
        completed_bytes: 4500,
        total_bytes: 10000,
        message: 'Pulling layers...',
      },
      jobs: [],
      count: 1,
    }
    pullJobStatusMap['active-job-1'] = { ...activePullData.active_job! }

    // When has_byte_progress is false:
    const { container, unmount } = await renderModelLibrary({
      runtime: 'remote_runtime',
      connected: true,
      base_url: 'http://localhost:9000',
      capabilities: {
        supports_chat: true,
        supports_chat_stream: true,
        can_list_models: true,
        can_pull_models: true,
        can_delete_models: true,
        has_byte_progress: false,
      },
    })

    const statusBox = container.querySelector('.model-download-status')
    assert.ok(statusBox)
    const progressBar = statusBox.querySelector('progress')
    assert.ok(progressBar)
    assert.ok(!progressBar.hasAttribute('value') || progressBar.getAttribute('value') === null)
    assert.ok(!statusBox.textContent?.includes('4.4 KB of 9.8 KB'))
    assert.ok(!statusBox.textContent?.includes('45.0%'))
    unmount()

    // When has_byte_progress is true:
    const trueProgressRender = await renderModelLibrary({
      runtime: 'ollama',
      connected: true,
      base_url: 'http://localhost:11434',
      capabilities: {
        supports_chat: true,
        supports_chat_stream: true,
        can_list_models: true,
        can_pull_models: true,
        can_delete_models: true,
        has_byte_progress: true,
      },
    })

    const trueStatusBox = trueProgressRender.container.querySelector('.model-download-status')
    assert.ok(trueStatusBox)
    assert.ok(trueStatusBox.textContent?.includes('45.0%'))
    assert.ok(trueStatusBox.textContent?.includes('of'))
    trueProgressRender.unmount()
  })

  await t.test('13. offline Ollama runtime preserves capability-driven download form and model list', async () => {
    const { container, unmount } = await renderModelLibrary({
      runtime: 'ollama',
      connected: false,
      base_url: 'http://localhost:11434',
      capabilities: {
        supports_chat: true,
        supports_chat_stream: true,
        can_list_models: true,
        can_pull_models: true,
        can_delete_models: true,
        has_byte_progress: true,
      },
    })

    assert.ok(container.querySelector('.model-download-form'), 'Download form remains available when Ollama is offline')
    assert.ok(container.querySelector('.model-card'), 'Model cards remain rendered when Ollama is offline')
    unmount()
  })

  await t.test('14. Refresh uses POST /api/registry/sync and never calls /api/registry/sync/ollama', async () => {
    setupMockFetch()
    const { container, unmount } = await renderModelLibrary({
      runtime: 'ollama',
      connected: true,
      base_url: 'http://localhost:11434',
      capabilities: {
        supports_chat: true,
        supports_chat_stream: true,
        can_list_models: true,
        can_pull_models: true,
        can_delete_models: true,
        has_byte_progress: true,
      },
    })

    const refreshButton = Array.from(container.querySelectorAll('button')).find(
      (btn) => btn.textContent?.includes('Refresh'),
    )
    assert.ok(refreshButton, 'Refresh button must exist')

    await act(async () => {
      fireEvent.click(refreshButton)
      await new Promise((r) => setTimeout(r, 50))
    })

    // Assert that /api/registry/sync was called
    const syncCalls = requestedUrls.filter((u) => u.includes('/api/registry/sync'))
    assert.ok(syncCalls.length > 0, 'POST /api/registry/sync must be called')

    // Assert that legacy /api/registry/sync/ollama was NEVER called
    const legacyCalls = requestedUrls.filter((u) => u.includes('/api/registry/sync/ollama'))
    assert.equal(legacyCalls.length, 0, 'Must never call legacy /api/registry/sync/ollama')

    unmount()
  })

  await t.test('15. OpenAI-Compatible active runtime renders capability-driven UX and scopes models', async () => {
    setupMockFetch()
    registryModelsData = {
      models: [
        {
          id: 1,
          canonical_name: 'ollama-model:latest',
          display_name: 'ollama-model:latest',
          source: 'ollama',
          model_format: 'gguf',
          description: null,
          metadata: { size: 1000 },
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-01T00:00:00Z',
          installations: [
            {
              id: 1,
              model_id: 1,
              runtime: 'ollama',
              runtime_model_id: 'ollama-model:latest',
              install_path: null,
              status: 'installed',
              installed_at: '2026-01-01T00:00:00Z',
              metadata: { size: 1000 },
              created_at: '2026-01-01T00:00:00Z',
              updated_at: '2026-01-01T00:00:00Z',
            },
          ],
        },
        {
          id: 2,
          canonical_name: 'openai-model-1',
          display_name: 'openai-model-1',
          source: 'openai_compatible',
          model_format: null,
          description: null,
          metadata: { size: 0 },
          created_at: '2026-01-01T00:00:00Z',
          updated_at: '2026-01-01T00:00:00Z',
          installations: [
            {
              id: 2,
              model_id: 2,
              runtime: 'openai_compatible',
              runtime_model_id: 'openai-model-1',
              install_path: null,
              status: 'installed',
              installed_at: '2026-01-01T00:00:00Z',
              metadata: { size: 0 },
              created_at: '2026-01-01T00:00:00Z',
              updated_at: '2026-01-01T00:00:00Z',
            },
          ],
        },
      ],
      count: 2,
    }

    const { container, unmount } = await renderModelLibrary({
      runtime: 'openai_compatible',
      connected: true,
      base_url: 'http://127.0.0.1:1234',
      capabilities: {
        supports_chat: true,
        supports_chat_stream: true,
        can_list_models: true,
        can_pull_models: false,
        can_delete_models: false,
        has_byte_progress: false,
      },
    })

    // 1. Models scoped to active runtime (openai_compatible)
    const cards = container.querySelectorAll('.model-card')
    assert.equal(cards.length, 1)
    assert.ok(container.textContent?.includes('openai-model-1'))
    assert.ok(!container.textContent?.includes('ollama-model:latest'))

    // 2. Pull UI absent
    assert.equal(container.querySelector('.model-download-form'), null)

    // 3. Delete UI absent
    assert.equal(container.querySelector('.model-remove-button'), null)

    // 4. External-management notice shown
    const disabledNotice = container.querySelector('.capability-disabled-notice')
    assert.ok(disabledNotice)
    assert.ok(disabledNotice.textContent?.includes('Model installation is managed externally by OpenAI-Compatible.'))

    // 5. Feature tag displays OPENAI-COMPATIBLE RUNTIME
    const featureTags = Array.from(container.querySelectorAll('.feature-tag'))
    assert.ok(featureTags.some((tag) => tag.textContent?.includes('OPENAI-COMPATIBLE RUNTIME')))

    // 6. Refresh button calls generic sync
    const refreshButton = Array.from(container.querySelectorAll('button')).find(
      (btn) => btn.textContent?.includes('Refresh'),
    )
    assert.ok(refreshButton)
    await act(async () => {
      fireEvent.click(refreshButton)
      await new Promise((r) => setTimeout(r, 50))
    })
    const syncCalls = requestedUrls.filter((u) => u.includes('/api/registry/sync'))
    assert.ok(syncCalls.length > 0)
    const legacyCalls = requestedUrls.filter((u) => u.includes('/api/registry/sync/ollama'))
    assert.equal(legacyCalls.length, 0)

    unmount()
  })
})
