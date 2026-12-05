import { register } from 'node:module'
register(new URL('./tsx_loader.mjs', import.meta.url))

import { JSDOM } from 'jsdom'

const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', {
  url: 'http://localhost:3000',
  pretendToBeVisual: true,
})

globalThis.window = dom.window as unknown as Window & typeof globalThis
globalThis.document = dom.window.document
globalThis.HTMLElement = dom.window.HTMLElement
globalThis.HTMLInputElement = dom.window.HTMLInputElement
globalThis.HTMLSelectElement = dom.window.HTMLSelectElement
globalThis.HTMLButtonElement = dom.window.HTMLButtonElement
globalThis.HTMLFormElement = dom.window.HTMLFormElement
globalThis.Event = dom.window.Event
globalThis.CustomEvent = dom.window.CustomEvent
globalThis.Node = dom.window.Node
globalThis.Element = dom.window.Element
globalThis.DocumentFragment = dom.window.DocumentFragment
globalThis.requestAnimationFrame = (cb: FrameRequestCallback) => setTimeout(cb, 0) as unknown as number
globalThis.cancelAnimationFrame = (id: number) => clearTimeout(id)
;(globalThis as unknown as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true

import test from 'node:test'
import assert from 'node:assert/strict'
import { useRef, useState } from 'react'
import { renderHook, act, waitFor } from '@testing-library/react'
import { useChatStream } from '../src/hooks/useChatStream.ts'
import type { ChatMessage } from '../src/types/index.ts'

function createAbortableFetch(events?: string[]) {
  return async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = String(input)
    if (url.includes('/cancel')) {
      return new Response(JSON.stringify({ cancelled: true }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      })
    }

    const signal = init?.signal
    const encoder = new TextEncoder()
    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        if (events) {
          for (const ev of events) {
            controller.enqueue(encoder.encode(ev))
          }
        }
        if (signal) {
          if (signal.aborted) {
            const err = new Error('The user aborted a request.')
            err.name = 'AbortError'
            try {
              controller.error(err)
            } catch {
              // Stream already closed or errored
            }
            return
          }
          signal.addEventListener('abort', () => {
            const err = new Error('The user aborted a request.')
            err.name = 'AbortError'
            try {
              controller.error(err)
            } catch {
              // Stream already closed or errored
            }
          })
        }
      },
    })

    return new Response(stream, {
      status: 200,
      headers: { 'Content-Type': 'text/event-stream' },
    })
  }
}

test('useChatStream hook test suite', async (t) => {
  // Scenario 1: generation creates fresh operation ID
  await t.test('1. generation creates fresh operation ID', async () => {
    const operationIds: string[] = []
    const originalFetch = globalThis.fetch

    globalThis.fetch = async (_input, init) => {
      const body = JSON.parse(init?.body as string)
      operationIds.push(body.operation_id)
      return createAbortableFetch([
        'event: delta\ndata: {"content": "ok"}\n\n',
        'event: done\ndata: {"done": true}\n\n',
      ])(_input, init)
    }

    try {
      const { result } = renderHook(() => {
        const [messages, setMessages] = useState<ChatMessage[]>([])
        const activeConversationIdRef = useRef<string | null>('conv-1')
        return {
          messages,
          stream: useChatStream({
            selectedModel: 'llama3.2:3b',
            currentConversationId: 'conv-1',
            activeConversationIdRef,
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

      await act(async () => {
        await result.current.stream.submitMessage('First prompt')
      })

      await act(async () => {
        await result.current.stream.submitMessage('Second prompt')
      })

      assert.equal(operationIds.length, 2)
      assert.notEqual(operationIds[0], operationIds[1])
      assert.ok(operationIds[0].length >= 10)
      assert.ok(operationIds[1].length >= 10)
    } finally {
      globalThis.fetch = originalFetch
    }
  })

  // Scenario 2: delta accumulation
  await t.test('2. delta accumulation', async () => {
    const originalFetch = globalThis.fetch
    globalThis.fetch = createAbortableFetch([
      'event: delta\ndata: {"content": "Hello "}\n\n',
      'event: delta\ndata: {"content": "world"}\n\n',
      'event: delta\ndata: {"content": "!"}\n\n',
      'event: done\ndata: {"done": true}\n\n',
    ])

    try {
      const { result } = renderHook(() => {
        const [messages, setMessages] = useState<ChatMessage[]>([])
        const activeConversationIdRef = useRef<string | null>('conv-1')
        return {
          messages,
          stream: useChatStream({
            selectedModel: 'llama3.2:3b',
            currentConversationId: 'conv-1',
            activeConversationIdRef,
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

      await act(async () => {
        await result.current.stream.submitMessage('Say hello')
      })

      await waitFor(() => {
        assert.equal(result.current.messages.length, 2)
        const assistant = result.current.messages[1]
        assert.equal(assistant.role, 'assistant')
        assert.equal(assistant.content, 'Hello world!')
      })
    } finally {
      globalThis.fetch = originalFetch
    }
  })

  // Scenario 3: successful completion
  await t.test('3. successful completion', async () => {
    let metadataReconciled = false
    const originalFetch = globalThis.fetch
    globalThis.fetch = createAbortableFetch([
      'event: delta\ndata: {"content": "Completed response"}\n\n',
      'event: done\ndata: {"done": true}\n\n',
    ])

    try {
      const { result } = renderHook(() => {
        const [messages, setMessages] = useState<ChatMessage[]>([])
        const activeConversationIdRef = useRef<string | null>('conv-1')
        return {
          messages,
          stream: useChatStream({
            selectedModel: 'llama3.2:3b',
            currentConversationId: 'conv-1',
            activeConversationIdRef,
            messages,
            setMessages,
            ensureConversation: async () => 'conv-1',
            reconcileConversationMetadata: async () => {
              metadataReconciled = true
            },
            temperature: 0.7,
            maxTokens: 512,
            systemPrompt: '',
          }),
        }
      })

      await act(async () => {
        await result.current.stream.submitMessage('Finish prompt')
      })

      await waitFor(() => {
        assert.equal(result.current.stream.sending, false)
        assert.equal(result.current.messages.length, 2)
        assert.equal(result.current.messages[1].status, 'completed')
        assert.equal(result.current.messages[1].content, 'Completed response')
        assert.equal(metadataReconciled, true)
      })
    } finally {
      globalThis.fetch = originalFetch
    }
  })

  // Scenario 4: partial-content error
  await t.test('4. partial-content error', async () => {
    const originalFetch = globalThis.fetch
    globalThis.fetch = createAbortableFetch([
      'event: delta\ndata: {"content": "Partial content before crash"}\n\n',
      'event: error\ndata: {"error": "Ollama crashed unexpectedly"}\n\n',
    ])

    try {
      const { result } = renderHook(() => {
        const [messages, setMessages] = useState<ChatMessage[]>([])
        const activeConversationIdRef = useRef<string | null>('conv-1')
        return {
          messages,
          stream: useChatStream({
            selectedModel: 'llama3.2:3b',
            currentConversationId: 'conv-1',
            activeConversationIdRef,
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

      await act(async () => {
        await result.current.stream.submitMessage('Doomed prompt')
      })

      await waitFor(() => {
        assert.equal(result.current.stream.sending, false)
        assert.equal(result.current.stream.streamError, 'Ollama crashed unexpectedly')
        assert.equal(result.current.messages.length, 2)
        const assistant = result.current.messages[1]
        assert.equal(assistant.content, 'Partial content before crash')
        assert.equal(assistant.status, 'error')
      })
    } finally {
      globalThis.fetch = originalFetch
    }
  })

  // Scenario 5: local cancellation
  await t.test('5. local cancellation', async () => {
    const originalFetch = globalThis.fetch
    // Stream with partial token then waits for abort
    globalThis.fetch = createAbortableFetch([
      'event: delta\ndata: {"content": "Tokens before user cancels"}\n\n',
    ])

    try {
      const { result } = renderHook(() => {
        const [messages, setMessages] = useState<ChatMessage[]>([])
        const activeConversationIdRef = useRef<string | null>('conv-1')
        return {
          messages,
          stream: useChatStream({
            selectedModel: 'llama3.2:3b',
            currentConversationId: 'conv-1',
            activeConversationIdRef,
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

      act(() => {
        void result.current.stream.submitMessage('Long task')
      })

      await waitFor(() => {
        assert.equal(result.current.stream.sending, true)
        assert.equal(result.current.messages.length, 2)
      })

      await act(async () => {
        await result.current.stream.stopGeneration()
      })

      await waitFor(() => {
        assert.equal(result.current.stream.sending, false)
        assert.equal(result.current.messages.length, 2)
        const assistant = result.current.messages[1]
        assert.equal(assistant.content, 'Tokens before user cancels')
        assert.equal(assistant.status, 'cancelled')
      })
    } finally {
      globalThis.fetch = originalFetch
    }
  })

  // Scenario 6: backend cancellation notification
  await t.test('6. backend cancellation notification', async () => {
    let cancelCalled = false
    let cancelConvId = ''
    let cancelOpId = ''
    const originalFetch = globalThis.fetch

    globalThis.fetch = async (input, init) => {
      const url = String(input)
      if (url.includes('/cancel')) {
        cancelCalled = true
        const match = url.match(/\/api\/conversations\/([^/]+)\/operations\/([^/]+)\/cancel/)
        if (match) {
          cancelConvId = decodeURIComponent(match[1])
          cancelOpId = decodeURIComponent(match[2])
        }
        return new Response(JSON.stringify({ cancelled: true }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        })
      }

      return createAbortableFetch([])(input, init)
    }

    try {
      const { result } = renderHook(() => {
        const [messages, setMessages] = useState<ChatMessage[]>([])
        const activeConversationIdRef = useRef<string | null>('conv-99')
        return {
          messages,
          stream: useChatStream({
            selectedModel: 'llama3.2:3b',
            currentConversationId: 'conv-99',
            activeConversationIdRef,
            messages,
            setMessages,
            ensureConversation: async () => 'conv-99',
            reconcileConversationMetadata: async () => {},
            temperature: 0.7,
            maxTokens: 512,
            systemPrompt: '',
          }),
        }
      })

      act(() => {
        void result.current.stream.submitMessage('Please stop soon')
      })

      await waitFor(() => {
        assert.equal(result.current.stream.sending, true)
      })

      await act(async () => {
        await result.current.stream.stopGeneration()
      })

      assert.equal(cancelCalled, true)
      assert.equal(cancelConvId, 'conv-99')
      assert.ok(cancelOpId.length >= 10)
    } finally {
      globalThis.fetch = originalFetch
    }
  })

  // Scenario 7: completion/cancel race
  await t.test('7. completion/cancel race', async () => {
    const originalFetch = globalThis.fetch
    globalThis.fetch = createAbortableFetch([
      'event: delta\ndata: {"content": "Fast finish"}\n\n',
      'event: done\ndata: {"done": true}\n\n',
    ])

    try {
      const { result } = renderHook(() => {
        const [messages, setMessages] = useState<ChatMessage[]>([])
        const activeConversationIdRef = useRef<string | null>('conv-1')
        return {
          messages,
          stream: useChatStream({
            selectedModel: 'llama3.2:3b',
            currentConversationId: 'conv-1',
            activeConversationIdRef,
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

      // Complete stream fully
      await act(async () => {
        await result.current.stream.submitMessage('Quick query')
      })

      await waitFor(() => {
        assert.equal(result.current.messages.length, 2)
        assert.equal(result.current.messages[1].status, 'completed')
      })

      // Now late stopGeneration runs
      await act(async () => {
        await result.current.stream.stopGeneration()
      })

      // Must remain completed, never overwritten by late cancel
      assert.equal(result.current.messages[1].status, 'completed')
      assert.equal(result.current.messages[1].content, 'Fast finish')
    } finally {
      globalThis.fetch = originalFetch
    }
  })

  // Scenario 8: retry does not duplicate user prompt
  await t.test('8. retry does not duplicate user prompt', async () => {
    const originalFetch = globalThis.fetch
    let capturedBody: Record<string, unknown> | null = null

    globalThis.fetch = async (input, init) => {
      capturedBody = JSON.parse(init?.body as string)
      return createAbortableFetch([
        'event: delta\ndata: {"content": "Retried answer"}\n\n',
        'event: done\ndata: {"done": true}\n\n',
      ])(input, init)
    }

    try {
      const initialHistory: ChatMessage[] = [
        { id: 'u1', role: 'user', content: 'What is 5*5?' },
        { id: 'a1', role: 'assistant', content: 'Failed half', status: 'error' },
      ]

      const { result } = renderHook(() => {
        const [messages, setMessages] = useState<ChatMessage[]>(initialHistory)
        const activeConversationIdRef = useRef<string | null>('conv-1')
        return {
          messages,
          stream: useChatStream({
            selectedModel: 'llama3.2:3b',
            currentConversationId: 'conv-1',
            activeConversationIdRef,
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

      await act(async () => {
        await result.current.stream.retryLastMessage()
      })

      await waitFor(() => {
        assert.equal(result.current.messages.length, 2)
        assert.equal(result.current.messages[0].content, 'What is 5*5?')
        assert.equal(result.current.messages[1].content, 'Retried answer')
        assert.equal(result.current.messages[1].status, 'completed')
        // Check captured body passed retry_user_message_id
        assert.equal(capturedBody?.retry_user_message_id, 'u1')
        // Must not duplicate user turn in messages array
        const userMessages = result.current.messages.filter((m) => m.role === 'user')
        assert.equal(userMessages.length, 1)
      })
    } finally {
      globalThis.fetch = originalFetch
    }
  })

  // Scenario 9: stale generation callback rejection
  await t.test('9. stale generation callback rejection', async () => {
    const originalFetch = globalThis.fetch
    let streamController: ReadableStreamDefaultController<Uint8Array> | null = null

    globalThis.fetch = async () => {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          streamController = controller
          controller.enqueue(new TextEncoder().encode('event: delta\ndata: {"content": "Gen1Chunk"}\n\n'))
        },
      })
      return new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream' },
      })
    }

    try {
      const { result } = renderHook(() => {
        const [messages, setMessages] = useState<ChatMessage[]>([])
        const activeConversationIdRef = useRef<string | null>('conv-1')
        return {
          messages,
          stream: useChatStream({
            selectedModel: 'llama3.2:3b',
            currentConversationId: 'conv-1',
            activeConversationIdRef,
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

      // Start generation 1
      act(() => {
        void result.current.stream.submitMessage('Gen 1 prompt')
      })

      await waitFor(() => {
        assert.equal(result.current.stream.sending, true)
      })

      // Invalidate generation 1 via abortActiveGeneration
      act(() => {
        result.current.stream.abortActiveGeneration()
      })

      // Stale late chunk from Gen 1 arrives
      if (streamController) {
        streamController.enqueue(new TextEncoder().encode('event: delta\ndata: {"content": "StaleGhost"}\n\n'))
      }

      await waitFor(() => {
        assert.equal(result.current.stream.sending, false)
        const assistant = result.current.messages.find((m) => m.role === 'assistant')
        if (assistant) {
          assert.ok(!assistant.content.includes('StaleGhost'), 'Stale chunk must be rejected')
        }
      })
    } finally {
      globalThis.fetch = originalFetch
    }
  })

  // Scenario 10: stale conversation callback rejection
  await t.test('10. stale conversation callback rejection', async () => {
    const originalFetch = globalThis.fetch
    let streamController: ReadableStreamDefaultController<Uint8Array> | null = null

    globalThis.fetch = async () => {
      const stream = new ReadableStream<Uint8Array>({
        start(controller) {
          streamController = controller
        },
      })
      return new Response(stream, {
        status: 200,
        headers: { 'Content-Type': 'text/event-stream' },
      })
    }

    try {
      const activeConvRef = { current: 'conv-A' as string | null }

      const { result } = renderHook(() => {
        const [messages, setMessages] = useState<ChatMessage[]>([])
        return {
          messages,
          stream: useChatStream({
            selectedModel: 'llama3.2:3b',
            currentConversationId: activeConvRef.current,
            activeConversationIdRef: activeConvRef,
            messages,
            setMessages,
            ensureConversation: async () => 'conv-A',
            reconcileConversationMetadata: async () => {},
            temperature: 0.7,
            maxTokens: 512,
            systemPrompt: '',
          }),
        }
      })

      act(() => {
        void result.current.stream.submitMessage('Conv A prompt')
      })

      await waitFor(() => {
        assert.equal(result.current.stream.sending, true)
      })

      // Switch active conversation to conv-B
      activeConvRef.current = 'conv-B'

      // Chunk for conv-A arrives
      if (streamController) {
        streamController.enqueue(new TextEncoder().encode('event: delta\ndata: {"content": "Late conv-A chunk"}\n\n'))
      }

      // Assert late chunk targeting superseded conversation does not mutate assistant turn
      const assistant = result.current.messages.find((m) => m.role === 'assistant')
      assert.ok(!assistant?.content.includes('Late conv-A chunk'), 'Superseded conversation chunk ignored')
    } finally {
      globalThis.fetch = originalFetch
    }
  })

  // Scenario 11: model switch abort/invalidation
  await t.test('11. model switch abort/invalidation', async () => {
    const originalFetch = globalThis.fetch
    globalThis.fetch = createAbortableFetch([])

    try {
      const { result } = renderHook(() => {
        const [messages, setMessages] = useState<ChatMessage[]>([])
        const activeConversationIdRef = useRef<string | null>('conv-1')
        return {
          messages,
          stream: useChatStream({
            selectedModel: 'llama3.2:3b',
            currentConversationId: 'conv-1',
            activeConversationIdRef,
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

      act(() => {
        void result.current.stream.submitMessage('Slow model query')
      })

      await waitFor(() => {
        assert.equal(result.current.stream.sending, true)
      })

      // Model switch triggers synchronous abort
      act(() => {
        result.current.stream.abortActiveGeneration()
      })

      assert.equal(result.current.stream.sending, false)
    } finally {
      globalThis.fetch = originalFetch
    }
  })

  // Scenario 12: unmount cleanup
  await t.test('12. unmount cleanup', async () => {
    let cancelCalled = false
    const originalFetch = globalThis.fetch

    globalThis.fetch = async (input, init) => {
      const url = String(input)
      if (url.includes('/cancel')) {
        cancelCalled = true
      }
      return createAbortableFetch([])(input, init)
    }

    try {
      const { result, unmount } = renderHook(() => {
        const [messages, setMessages] = useState<ChatMessage[]>([])
        const activeConversationIdRef = useRef<string | null>('conv-1')
        return {
          messages,
          stream: useChatStream({
            selectedModel: 'llama3.2:3b',
            currentConversationId: 'conv-1',
            activeConversationIdRef,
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

      act(() => {
        void result.current.stream.submitMessage('Active stream before unmount')
      })

      await waitFor(() => {
        assert.equal(result.current.stream.sending, true)
      })

      // Unmount hook
      unmount()

      // Confirm unmount cleans up locally without firing backend cancel calls
      assert.equal(cancelCalled, false, 'Unmount should not fire unnecessary backend cancel')
    } finally {
      globalThis.fetch = originalFetch
    }
  })
})
