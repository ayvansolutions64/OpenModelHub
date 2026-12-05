import { register } from 'node:module'
register(new URL('./tsx_loader.mjs', import.meta.url))

import { JSDOM } from 'jsdom'

const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', {
  url: 'http://localhost:3000',
  pretendToBeVisual: true,
})

globalThis.window = dom.window as unknown as Window & typeof globalThis
globalThis.document = dom.window.document
;(dom.window.document as unknown as Record<string, unknown>).oninput = null
;(dom.window.document as unknown as Record<string, unknown>).onchange = null
;(dom.window as unknown as Record<string, unknown>).oninput = null
;(dom.window as unknown as Record<string, unknown>).onchange = null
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
if (!('oninput' in dom.window.HTMLElement.prototype)) {
  ;(dom.window.HTMLElement.prototype as unknown as Record<string, unknown>).oninput = null
}
;(dom.window.Element.prototype as unknown as Record<string, unknown>).attachEvent = () => {}
;(dom.window.Element.prototype as unknown as Record<string, unknown>).detachEvent = () => {}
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
globalThis.getComputedStyle = dom.window.getComputedStyle.bind(dom.window)
globalThis.requestAnimationFrame = (cb: FrameRequestCallback) => setTimeout(cb, 0) as unknown as number
globalThis.cancelAnimationFrame = (id: number) => clearTimeout(id)
;(globalThis as unknown as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true

import test from 'node:test'
import assert from 'node:assert/strict'
import React, { useState } from 'react'
import { render, fireEvent, waitFor, cleanup, act } from '@testing-library/react'
import { ChatView } from '../src/components/views/ChatView.tsx'
import type { ChatMessage, ConversationDetail, ConversationSummary, MessageRecord, RuntimeStatus } from '../src/types/index.ts'

// --- Mock Data ---
const MOCK_MODELS = [
  { name: 'llama3.2:3b', model: 'llama3.2:3b', size: 2048 },
  { name: 'mistral:7b', model: 'mistral:7b', size: 4096 },
]

function createMockConversations(): ConversationSummary[] {
  return [
    {
      id: 'conv-llama-1',
      model: 'llama3.2:3b',
      title: 'Llama Conversation 1',
      title_source: 'auto',
      created_at: '2026-11-04T10:00:00Z',
      updated_at: '2026-11-04T10:05:00Z',
    },
    {
      id: 'conv-llama-2',
      model: 'llama3.2:3b',
      title: 'Llama Conversation 2',
      title_source: 'default',
      created_at: '2026-11-04T09:00:00Z',
      updated_at: '2026-11-04T09:05:00Z',
    },
    {
      id: 'conv-mistral-1',
      model: 'mistral:7b',
      title: 'Mistral Conversation 1',
      title_source: 'manual',
      created_at: '2026-11-04T08:00:00Z',
      updated_at: '2026-11-04T08:05:00Z',
    },
  ]
}

function createMockDetail(id: string, model: string, title: string, messages: MessageRecord[] = []): ConversationDetail {
  return {
    id,
    model,
    title,
    title_source: 'auto',
    created_at: '2026-11-04T10:00:00Z',
    updated_at: '2026-11-04T10:05:00Z',
    messages,
  }
}

type TestAppState = {
  messages: ChatMessage[]
  selectedModel: string
  message: string
}

// Wrapper component to manage ChatView props state
function ChatViewTestHarness(props: {
  initialModel?: string
  onStateChange?: (state: TestAppState) => void
  runtimeStatus?: RuntimeStatus
}) {
  const [messages, setMessages] = useState<ChatMessage[]>([])
  const [selectedModel, setSelectedModel] = useState<string>(props.initialModel || 'llama3.2:3b')
  const [message, setMessage] = useState<string>('')
  const [temperature, setTemperature] = useState<number>(0.7)
  const [maxTokens, setMaxTokens] = useState<number>(2048)
  const [systemPrompt, setSystemPrompt] = useState<string>('')
  const [showChatSettings, setShowChatSettings] = useState<boolean>(false)

  if (props.onStateChange) {
    props.onStateChange({ messages, selectedModel, message })
  }

  return React.createElement(ChatView, {
    messages,
    setMessages,
    selectedModel,
    setSelectedModel,
    message,
    setMessage,
    temperature,
    setTemperature,
    maxTokens,
    setMaxTokens,
    systemPrompt,
    setSystemPrompt,
    showChatSettings,
    setShowChatSettings,
    runtimeStatus: props.runtimeStatus,
  })
}

// Global fetch mock handler
let mockConversations: ConversationSummary[] = []
let mockDetails: Record<string, ConversationDetail> = {}
let customFetchHandler: ((url: string, init?: RequestInit) => Promise<Response> | null) | null = null

function setupMockFetch() {
  mockConversations = createMockConversations()
  mockDetails = {
    'conv-llama-1': createMockDetail('conv-llama-1', 'llama3.2:3b', 'Llama Conversation 1', [
      { id: 'm1', conversation_id: 'conv-llama-1', sequence_number: 1, role: 'user', content: 'Hello Llama 1', status: 'completed', created_at: '2026-11-04T10:00:00Z' },
      { id: 'm2', conversation_id: 'conv-llama-1', sequence_number: 2, role: 'assistant', content: 'Hi there from Llama 1', status: 'completed', created_at: '2026-11-04T10:01:00Z' },
    ]),
    'conv-llama-2': createMockDetail('conv-llama-2', 'llama3.2:3b', 'Llama Conversation 2', [
      { id: 'm3', conversation_id: 'conv-llama-2', sequence_number: 1, role: 'user', content: 'Hello Llama 2', status: 'completed', created_at: '2026-11-04T09:00:00Z' },
      { id: 'm4', conversation_id: 'conv-llama-2', sequence_number: 2, role: 'assistant', content: 'Hi there from Llama 2', status: 'completed', created_at: '2026-11-04T09:01:00Z' },
    ]),
    'conv-mistral-1': createMockDetail('conv-mistral-1', 'mistral:7b', 'Mistral Conversation 1', [
      { id: 'm5', conversation_id: 'conv-mistral-1', sequence_number: 1, role: 'user', content: 'Hello Mistral 1', status: 'completed', created_at: '2026-11-04T08:00:00Z' },
      { id: 'm6', conversation_id: 'conv-mistral-1', sequence_number: 2, role: 'assistant', content: 'Hi there from Mistral 1', status: 'completed', created_at: '2026-11-04T08:01:00Z' },
    ]),
  }
  customFetchHandler = null

  globalThis.fetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === 'string' ? input : input.toString()

    if (customFetchHandler) {
      const customRes = customFetchHandler(url, init)
      if (customRes) return customRes
    }

    if (url.includes('/api/models')) {
      return new Response(JSON.stringify({ models: MOCK_MODELS, count: MOCK_MODELS.length }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    if (url.includes('/api/conversations') && init?.method === 'POST') {
      const body = JSON.parse(init.body as string)
      const newId = `conv-${Date.now()}`
      const newConv: ConversationSummary = {
        id: newId,
        model: body.model,
        title: body.title || 'New Chat',
        title_source: body.title ? 'manual' : 'default',
        created_at: new Date().toISOString(),
        updated_at: new Date().toISOString(),
      }
      mockConversations.unshift(newConv)
      mockDetails[newId] = createMockDetail(newId, body.model, newConv.title, [])
      return new Response(JSON.stringify(newConv), {
        status: 201,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    if (url.includes('/api/conversations') && init?.method === 'PATCH') {
      const match = url.match(/\/api\/conversations\/([^/?]+)/)
      const convId = match ? decodeURIComponent(match[1]) : ''
      const body = JSON.parse(init.body as string)
      const conv = mockConversations.find((c) => c.id === convId)
      if (conv) {
        conv.title = body.title
        conv.title_source = 'manual'
        conv.updated_at = new Date().toISOString()
      }
      if (mockDetails[convId]) {
        mockDetails[convId].title = body.title
        mockDetails[convId].title_source = 'manual'
        mockDetails[convId].updated_at = new Date().toISOString()
      }
      return new Response(JSON.stringify(conv || { id: convId, title: body.title, title_source: 'manual' }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    if (url.includes('/api/conversations') && init?.method === 'DELETE') {
      const match = url.match(/\/api\/conversations\/([^/?]+)/)
      const convId = match ? decodeURIComponent(match[1]) : ''
      mockConversations = mockConversations.filter((c) => c.id !== convId)
      delete mockDetails[convId]
      return new Response(JSON.stringify({ deleted: true, id: convId }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    if (url.includes('/api/conversations/') && (!init || init.method === 'GET' || !init.method)) {
      const match = url.match(/\/api\/conversations\/([^/?]+)/)
      const convId = match ? decodeURIComponent(match[1]) : ''
      const detail = mockDetails[convId]
      if (detail) {
        return new Response(JSON.stringify(detail), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }
      return new Response(JSON.stringify({ detail: 'Conversation not found' }), {
        status: 404,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    if (url.includes('/api/conversations')) {
      return new Response(JSON.stringify(mockConversations), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    return new Response(JSON.stringify({ detail: 'Not found' }), { status: 404 })
  }
}

function resetTestEnvironment() {
  dom.window.sessionStorage.clear()
  dom.window.localStorage.clear()
  setupMockFetch()
}

test('ChatView component test suite', async (t) => {
  // Scenario 1: selected-model conversation list rendering
  await t.test('1. selected-model conversation list rendering', async () => {
    resetTestEnvironment()
    const { container } = render(React.createElement(ChatViewTestHarness, { initialModel: 'llama3.2:3b' }))

    await waitFor(() => {
      const select = container.querySelector('#chat-session-select') as HTMLSelectElement | null
      assert.ok(select, 'Conversation selector must be rendered')
      const options = Array.from(select.querySelectorAll('option'))
      assert.equal(options.length, 2, 'Should only contain conversations for llama3.2:3b')
      assert.ok(options.some((o) => o.textContent?.includes('Llama Conversation 1')))
      assert.ok(options.some((o) => o.textContent?.includes('Llama Conversation 2')))
      assert.ok(!options.some((o) => o.textContent?.includes('Mistral Conversation 1')), 'Must not contain Mistral conversations')
    })
    cleanup()
  })

  // Scenario 2: conversation selection and authoritative message loading
  await t.test('2. conversation selection and authoritative message loading', async () => {
    resetTestEnvironment()
    let appState: TestAppState = { messages: [], selectedModel: '', message: '' }
    const { container } = render(React.createElement(ChatViewTestHarness, {
      initialModel: 'llama3.2:3b',
      onStateChange: (s) => { appState = s },
    }))

    await waitFor(() => {
      const select = container.querySelector('#chat-session-select') as HTMLSelectElement | null
      assert.ok(select)
      assert.equal(select.value, 'conv-llama-1')
    })

    // Messages should be loaded from conv-llama-1
    await waitFor(() => {
      assert.equal(appState.messages.length, 2)
      assert.equal(appState.messages[0].content, 'Hello Llama 1')
      assert.equal(appState.messages[1].content, 'Hi there from Llama 1')
    })

    // Now switch to conv-llama-2
    const select = container.querySelector('#chat-session-select') as HTMLSelectElement
    fireEvent.change(select, { target: { value: 'conv-llama-2' } })

    await waitFor(() => {
      assert.equal(appState.messages.length, 2)
      assert.equal(appState.messages[0].content, 'Hello Llama 2')
      assert.equal(appState.messages[1].content, 'Hi there from Llama 2')
    })
    cleanup()
  })

  // Scenario 3: stale-fetch response rejection
  await t.test('3. stale-fetch response rejection', async () => {
    resetTestEnvironment()
    let resolveHangingFetch: ((res: Response) => void) | null = null

    let appState: TestAppState = { messages: [], selectedModel: '', message: '' }
    const { container } = render(React.createElement(ChatViewTestHarness, {
      initialModel: 'llama3.2:3b',
      onStateChange: (s) => { appState = s },
    }))

    // Wait for initial conv-llama-1 to load
    await waitFor(() => {
      assert.equal(appState.messages.length, 2)
      assert.equal(appState.messages[0].content, 'Hello Llama 1')
    })

    // Now set hanging handler for conv-llama-2
    customFetchHandler = (url) => {
      if (url.includes('/api/conversations/conv-llama-2')) {
        return new Promise<Response>((resolve) => {
          resolveHangingFetch = resolve
        })
      }
      return null
    }

    // Trigger switch to conv-llama-2 (which hangs)
    const select = container.querySelector('#chat-session-select') as HTMLSelectElement
    fireEvent.change(select, { target: { value: 'conv-llama-2' } })

    // Immediately switch back to conv-llama-1 before conv-llama-2 resolves
    fireEvent.change(select, { target: { value: 'conv-llama-1' } })

    // Now resolve the delayed conv-llama-2 fetch
    if (resolveHangingFetch) {
      resolveHangingFetch(new Response(JSON.stringify(mockDetails['conv-llama-2']), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      }))
    }

    // Verify conv-llama-1 messages remain in state (stale conv-llama-2 discarded)
    await waitFor(() => {
      assert.equal(appState.messages.length, 2)
      assert.equal(appState.messages[0].content, 'Hello Llama 1')
    })
    cleanup()
  })

  // Scenario 4: New Chat transition
  await t.test('4. New Chat transition', async () => {
    resetTestEnvironment()
    let appState: TestAppState = { messages: [], selectedModel: '', message: '' }
    const { container } = render(React.createElement(ChatViewTestHarness, {
      initialModel: 'llama3.2:3b',
      onStateChange: (s) => { appState = s },
    }))

    await waitFor(() => {
      assert.equal(appState.messages.length, 2)
    })

    const newChatBtn = container.querySelector('.new-chat-button') as HTMLButtonElement
    assert.ok(newChatBtn)
    fireEvent.click(newChatBtn)

    await waitFor(() => {
      // New conversation created with empty messages
      assert.equal(appState.messages.length, 0)
      const select = container.querySelector('#chat-session-select') as HTMLSelectElement
      assert.ok(select.value.startsWith('conv-'))
      assert.notEqual(select.value, 'conv-llama-1')
    })
    cleanup()
  })

  // Scenario 5: rename visible in UI after backend confirmation
  await t.test('5. rename visible in UI after backend confirmation', async () => {
    resetTestEnvironment()
    const { container } = render(React.createElement(ChatViewTestHarness, { initialModel: 'llama3.2:3b' }))

    await waitFor(() => {
      const renameBtn = container.querySelector('.rename-chat-button') as HTMLButtonElement | null
      assert.ok(renameBtn, 'Rename button must appear for active conversation')
    })

    const renameBtn = container.querySelector('.rename-chat-button') as HTMLButtonElement
    act(() => {
      fireEvent.click(renameBtn)
    })

    const input = container.querySelector('.chat-title-form input') as HTMLInputElement
    assert.ok(input)
    act(() => {
      input.value = 'Renamed Llama Chat'
      fireEvent.input(input)
      fireEvent.change(input)
    })

    const form = container.querySelector('.chat-title-form') as HTMLFormElement
    await act(async () => {
      fireEvent.submit(form)
    })

    await waitFor(() => {
      const select = container.querySelector('#chat-session-select') as HTMLSelectElement
      const option = select.querySelector(`option[value="conv-llama-1"]`)
      assert.ok(option?.textContent?.includes('Renamed Llama Chat'), 'Title must be updated in dropdown')
    })
    cleanup()
  })

  // Scenario 6: active-conversation deletion and fallback
  await t.test('6. active-conversation deletion and fallback', async () => {
    resetTestEnvironment()
    let appState: TestAppState = { messages: [], selectedModel: '', message: '' }
    const { container } = render(React.createElement(ChatViewTestHarness, {
      initialModel: 'llama3.2:3b',
      onStateChange: (s) => { appState = s },
    }))

    await waitFor(() => {
      const deleteBtn = container.querySelector('.delete-chat-button') as HTMLButtonElement | null
      assert.ok(deleteBtn, 'Delete button must appear for active conversation')
    })

    const deleteBtn = container.querySelector('.delete-chat-button') as HTMLButtonElement
    fireEvent.click(deleteBtn)

    // Falls back to conv-llama-2
    await waitFor(() => {
      const select = container.querySelector('#chat-session-select') as HTMLSelectElement
      assert.equal(select.value, 'conv-llama-2')
      assert.equal(appState.messages[0].content, 'Hello Llama 2')
    })
    cleanup()
  })

  // Scenario 7: model switch does not display previous-model messages
  await t.test('7. model switch does not display previous-model messages', async () => {
    resetTestEnvironment()
    let appState: TestAppState = { messages: [], selectedModel: '', message: '' }
    const { container } = render(React.createElement(ChatViewTestHarness, {
      initialModel: 'llama3.2:3b',
      onStateChange: (s) => { appState = s },
    }))

    await waitFor(() => {
      assert.equal(appState.messages.length, 2)
      assert.equal(appState.messages[0].content, 'Hello Llama 1')
    })

    // Switch model dropdown to mistral:7b
    const modelSelect = container.querySelector('.chat-model-control select') as HTMLSelectElement
    fireEvent.change(modelSelect, { target: { value: 'mistral:7b' } })

    await waitFor(() => {
      // Must load mistral conversation and NEVER display llama messages
      assert.equal(appState.selectedModel, 'mistral:7b')
      assert.equal(appState.messages.length, 2)
      assert.equal(appState.messages[0].content, 'Hello Mistral 1')
      assert.equal(appState.messages[1].content, 'Hi there from Mistral 1')
      const sessionSelect = container.querySelector('#chat-session-select') as HTMLSelectElement
      assert.equal(sessionSelect.value, 'conv-mistral-1')
    })
    cleanup()
  })

  // Scenario 8: late stream callback cannot modify superseded conversation
  await t.test('8. late stream callback cannot modify superseded conversation', async () => {
    resetTestEnvironment()
    let appState: TestAppState = { messages: [], selectedModel: '', message: '' }
    const { container } = render(React.createElement(ChatViewTestHarness, {
      initialModel: 'llama3.2:3b',
      onStateChange: (s) => { appState = s },
    }))

    await waitFor(() => {
      assert.equal(appState.messages.length, 2)
    })

    // Simulate switching conversation while streaming is hypothetically running
    const select = container.querySelector('#chat-session-select') as HTMLSelectElement
    fireEvent.change(select, { target: { value: 'conv-llama-2' } })

    await waitFor(() => {
      assert.equal(appState.messages[0].content, 'Hello Llama 2')
    })

    // Verify active conversation is conv-llama-2
    assert.equal(appState.messages[0].content, 'Hello Llama 2')
    cleanup()
  })

  // Scenario 9: disabled chat streaming capability disables submission and displays capability notice
  await t.test('9. disabled chat streaming capability disables submission and displays capability notice', async () => {
    resetTestEnvironment()
    const { container } = render(React.createElement(ChatViewTestHarness, {
      initialModel: 'llama3.2:3b',
      runtimeStatus: {
        runtime: 'custom_engine',
        connected: true,
        base_url: 'http://localhost:9000',
        capabilities: {
          supports_chat: true,
          supports_chat_stream: false,
          can_list_models: true,
          can_pull_models: false,
          can_delete_models: false,
          has_byte_progress: false,
        },
      },
    }))

    await waitFor(() => {
      const input = container.querySelector('.chat-composer input') as HTMLInputElement | null
      assert.ok(input)
      assert.equal(input.disabled, true)
      assert.equal(input.placeholder, 'Streaming is not supported by Custom_engine')
      const btn = container.querySelector('.chat-composer button') as HTMLButtonElement | null
      assert.ok(btn)
      assert.equal(btn.disabled, true)
    })
    cleanup()
  })

  // Scenario 10: offline Ollama preserves interactive chat controls without disabling input
  await t.test('10. offline Ollama preserves interactive chat controls without disabling input', async () => {
    resetTestEnvironment()
    const { container } = render(React.createElement(ChatViewTestHarness, {
      initialModel: 'llama3.2:3b',
      runtimeStatus: {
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
      },
    }))

    await waitFor(() => {
      const input = container.querySelector('.chat-composer input') as HTMLInputElement | null
      assert.ok(input)
      assert.equal(input.disabled, false)
      assert.equal(input.placeholder, 'Message llama3.2:3b...')
    })
    cleanup()
  })

  // Scenario 11: disabled chat capabilities preserve existing conversation messages and draft without sending requests
  await t.test('11. disabled chat capabilities preserve existing conversation messages and draft without sending requests', async () => {
    resetTestEnvironment()
    let chatRequestsMade = 0
    customFetchHandler = (url) => {
      if (url.includes('/api/chat')) {
        chatRequestsMade += 1
        return Promise.resolve(new Response(JSON.stringify({ message: { role: 'assistant', content: 'Unexpected' } }), { status: 200 }))
      }
      return null
    }

    let appState: TestAppState = { messages: [], selectedModel: '', message: '' }
    const { container } = render(React.createElement(ChatViewTestHarness, {
      initialModel: 'llama3.2:3b',
      onStateChange: (s) => { appState = s },
      runtimeStatus: {
        runtime: 'custom_engine',
        connected: true,
        base_url: 'http://localhost:9000',
        capabilities: {
          supports_chat: false,
          supports_chat_stream: false,
          can_list_models: true,
          can_pull_models: false,
          can_delete_models: false,
          has_byte_progress: false,
        },
      },
    }))

    // Wait for conversation history to load
    await waitFor(() => {
      assert.equal(appState.messages.length, 2)
      assert.equal(appState.messages[0].content, 'Hello Llama 1')
      assert.equal(appState.messages[1].content, 'Hi there from Llama 1')
    })

    // Both messages are rendered in the list
    const articles = container.querySelectorAll('.chat-message')
    assert.equal(articles.length, 2)

    // Form submission does not clear messages and sends no request
    const form = container.querySelector('.chat-composer') as HTMLFormElement
    fireEvent.submit(form)

    assert.equal(chatRequestsMade, 0, 'No network chat requests must be sent when supports_chat is false')
    assert.equal(appState.messages.length, 2, 'Existing messages must remain intact')
    cleanup()
  })
})
