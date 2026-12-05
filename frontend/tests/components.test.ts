import { register } from 'node:module'
register(new URL('./tsx_loader.mjs', import.meta.url))

import { JSDOM } from 'jsdom'

const dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', {
  url: 'http://localhost:3000',
  pretendToBeVisual: true,
})

globalThis.window = dom.window as unknown as Window & typeof globalThis
globalThis.document = dom.window.document
;(dom.window.Element.prototype as unknown as Record<string, unknown>).attachEvent = () => {}
;(dom.window.Element.prototype as unknown as Record<string, unknown>).detachEvent = () => {}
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
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import React, { useState } from 'react'
import { render, fireEvent, cleanup, act, waitFor } from '@testing-library/react'
import { ChatToolbar } from '../src/components/chat/ChatToolbar.tsx'
import { ChatSettingsPanel } from '../src/components/chat/ChatSettingsPanel.tsx'
import { ChatMessageList } from '../src/components/chat/ChatMessageList.tsx'
import { ChatInputArea } from '../src/components/chat/ChatInputArea.tsx'
import { DashboardView } from '../src/components/views/DashboardView.tsx'
import { Sidebar } from '../src/components/layout/Sidebar.tsx'
import { Statusbar } from '../src/components/layout/Statusbar.tsx'
import {
  DEFAULT_OLLAMA_CAPABILITIES,
  DEFAULT_RUNTIME_CAPABILITIES,
  formatRuntimeName,
} from '../src/utils/runtime.ts'
import type { ChatMessage, ConversationSummary } from '../src/types/index.ts'

const __filename = fileURLToPath(import.meta.url)
const __dirname = path.dirname(__filename)

test('Presentational Chat Components suite', async (t) => {
  // 1. ChatToolbar: session controls and callbacks
  await t.test('1. ChatToolbar renders controls and triggers session callbacks', async () => {
    let newChatCalled = false
    let selectedConvId = ''
    let renameArgs: [string, string] | null = null
    let deleteId = ''
    let settingsToggled = false

    const mockConversations: ConversationSummary[] = [
      {
        id: 'c1',
        model: 'llama3.2:3b',
        title: 'Conversation One',
        created_at: '2026-11-09T10:00:00Z',
        updated_at: '2026-11-09T10:00:00Z',
      },
      {
        id: 'c2',
        model: 'llama3.2:3b',
        title: 'Conversation Two',
        created_at: '2026-11-09T11:00:00Z',
        updated_at: '2026-11-09T11:00:00Z',
      },
    ]

    const { container } = render(
      React.createElement(ChatToolbar, {
        modelConversations: mockConversations,
        currentConversation: mockConversations[0],
        currentConversationId: 'c1',
        isCreatingConversation: false,
        messagesLoading: false,
        sending: false,
        selectedModel: 'llama3.2:3b',
        showChatSettings: false,
        onNewChat: () => {
          newChatCalled = true
        },
        onSelectConversation: (id) => {
          selectedConvId = id
        },
        onRenameConversation: (id, title) => {
          renameArgs = [id, title]
        },
        onDeleteConversation: (id) => {
          deleteId = id
        },
        onToggleChatSettings: () => {
          settingsToggled = true
        },
      }),
    )

    // New Chat
    const newChatBtn = container.querySelector('.new-chat-button') as HTMLButtonElement
    fireEvent.click(newChatBtn)
    assert.equal(newChatCalled, true)

    // Select change
    const select = container.querySelector('#chat-session-select') as HTMLSelectElement
    fireEvent.change(select, { target: { value: 'c2' } })
    assert.equal(selectedConvId, 'c2')

    // Rename interaction
    const renameBtn = container.querySelector('.rename-chat-button') as HTMLButtonElement
    act(() => {
      fireEvent.click(renameBtn)
    })
    const renameInput = container.querySelector('.chat-title-form input') as HTMLInputElement
    act(() => {
      renameInput.value = 'Renamed Title'
      fireEvent.change(renameInput)
    })
    const renameForm = container.querySelector('.chat-title-form') as HTMLFormElement
    await act(async () => {
      fireEvent.submit(renameForm)
    })
    assert.deepEqual(renameArgs, ['c1', 'Renamed Title'])

    // Wait for rename form to close
    await waitFor(() => {
      const deleteBtn = container.querySelector('.delete-chat-button') as HTMLButtonElement | null
      assert.ok(deleteBtn)
    })
    const deleteBtn = container.querySelector('.delete-chat-button') as HTMLButtonElement
    fireEvent.click(deleteBtn)
    assert.equal(deleteId, 'c1')

    // Toggle settings
    const toggleBtn = container.querySelector('.chat-session-right button') as HTMLButtonElement
    fireEvent.click(toggleBtn)
    assert.equal(settingsToggled, true)

    cleanup()
  })

  // 2. ChatSettingsPanel: updates values and resets
  await t.test('2. ChatSettingsPanel updates temperature, tokens, prompt and resets', () => {
    function Harness() {
      const [temp, setTemp] = useState(0.7)
      const [tokens, setTokens] = useState(512)
      const [prompt, setPrompt] = useState('Act as helper')

      return React.createElement(ChatSettingsPanel, {
        temperature: temp,
        setTemperature: setTemp,
        maxTokens: tokens,
        setMaxTokens: setTokens,
        systemPrompt: prompt,
        setSystemPrompt: setPrompt,
        sending: false,
      })
    }

    const { container } = render(React.createElement(Harness))

    const tempInput = container.querySelector('#chat-temperature') as HTMLInputElement
    assert.equal(tempInput.value, '0.7')
    fireEvent.change(tempInput, { target: { value: '1.2' } })
    assert.equal(tempInput.value, '1.2')

    const tokensInput = container.querySelector('#chat-max-tokens') as HTMLInputElement
    assert.equal(tokensInput.value, '512')
    fireEvent.change(tokensInput, { target: { value: '1024' } })
    assert.equal(tokensInput.value, '1024')

    const promptInput = container.querySelector('#chat-system-prompt') as HTMLTextAreaElement
    assert.equal(promptInput.value, 'Act as helper')
    fireEvent.change(promptInput, { target: { value: 'Updated prompt' } })
    assert.equal(promptInput.value, 'Updated prompt')

    // Reset button
    const resetBtn = container.querySelector('.secondary-button') as HTMLButtonElement
    fireEvent.click(resetBtn)
    assert.equal(tempInput.value, '0.7')
    assert.equal(tokensInput.value, '512')
    assert.equal(promptInput.value, '')

    cleanup()
  })

  // 3. ChatMessageList: renders messages, thinking row, error banner, and invokes actions
  await t.test('3. ChatMessageList renders messages, status, and handles stop/retry', () => {
    let stopCalled = false
    let retryCalled = false

    const mockMessages: ChatMessage[] = [
      { id: '1', role: 'user', content: 'Hello', status: 'completed' },
      { id: '2', role: 'assistant', content: 'World', status: 'cancelled' },
    ]

    const { container, rerender } = render(
      React.createElement(ChatMessageList, {
        modelsLoading: false,
        modelsError: '',
        hasModels: true,
        messagesLoading: false,
        messages: mockMessages,
        selectedModel: 'llama3.2:3b',
        sending: true,
        error: 'Test error message',
        onSelectSuggestion: () => {},
        onStop: () => {
          stopCalled = true
        },
        onRetry: () => {
          retryCalled = true
        },
      }),
    )

    const articles = container.querySelectorAll('.chat-message')
    assert.equal(articles.length, 2)
    assert.ok(articles[1].textContent?.includes('(cancelled)'))

    const stopBtn = container.querySelector('.stop-generation-button') as HTMLButtonElement
    assert.ok(stopBtn)
    fireEvent.click(stopBtn)
    assert.equal(stopCalled, true)

    // Retry button is disabled while sending
    const disabledRetryBtn = container.querySelector('.retry-button') as HTMLButtonElement
    assert.ok(disabledRetryBtn.disabled)

    // Re-render when sending has stopped
    rerender(
      React.createElement(ChatMessageList, {
        modelsLoading: false,
        modelsError: '',
        hasModels: true,
        messagesLoading: false,
        messages: mockMessages,
        selectedModel: 'llama3.2:3b',
        sending: false,
        error: 'Test error message',
        onSelectSuggestion: () => {},
        onStop: () => {},
        onRetry: () => {
          retryCalled = true
        },
      }),
    )

    const retryBtn = container.querySelector('.retry-button') as HTMLButtonElement
    assert.ok(!retryBtn.disabled)
    fireEvent.click(retryBtn)
    assert.equal(retryCalled, true)

    cleanup()
  })

  // 4. ChatInputArea: submits prompt and shows composer note
  await t.test('4. ChatInputArea handles submission and disabled state', () => {
    let submitted = false
    const { container } = render(
      React.createElement(ChatInputArea, {
        message: 'Draft message',
        setMessage: () => {},
        selectedModel: 'llama3.2:3b',
        modelsLoading: false,
        sending: false,
        onSubmit: (e) => {
          e.preventDefault()
          submitted = true
        },
      }),
    )

    const input = container.querySelector('.chat-composer input') as HTMLInputElement
    assert.equal(input.value, 'Draft message')

    const form = container.querySelector('.chat-composer') as HTMLFormElement
    fireEvent.submit(form)
    assert.equal(submitted, true)

    const note = container.querySelector('.composer-note')
    assert.ok(note?.textContent?.includes('Using llama3.2:3b'))

    cleanup()
  })

  // 5. Architectural assertion: App.tsx has no duplicate message cache
  await t.test('5. Architectural assertion: App.tsx has no duplicate message cache', () => {
    const appPath = path.resolve(__dirname, '../src/App.tsx')
    const appSource = fs.readFileSync(appPath, 'utf-8')

    assert.ok(!appSource.includes('conversationsByModel'), 'App.tsx must not contain conversationsByModel')
    assert.ok(!appSource.includes('activeChatMessages'), 'App.tsx must not contain activeChatMessages')
    assert.ok(!appSource.includes('setActiveChatMessages'), 'App.tsx must not contain setActiveChatMessages')
    assert.ok(!appSource.includes('handleUpdateModelConversation'), 'App.tsx must not contain handleUpdateModelConversation')
  })

  // 6. ChatInputArea: disables input and surfaces note when supportsChat is false
  await t.test('6. ChatInputArea disables input and displays notice when supportsChat is false', () => {
    let submitted = false
    const { container } = render(
      React.createElement(ChatInputArea, {
        message: 'Draft message',
        setMessage: () => {},
        selectedModel: 'llama3.2:3b',
        modelsLoading: false,
        sending: false,
        runtime: 'custom_runtime',
        supportsChat: false,
        supportsChatStream: true,
        onSubmit: (e) => {
          e.preventDefault()
          submitted = true
        },
      }),
    )

    const input = container.querySelector('.chat-composer input') as HTMLInputElement
    assert.equal(input.disabled, true, 'Input should be disabled when supportsChat is false')
    assert.equal(input.placeholder, 'Chat is not supported by Custom_runtime')

    const button = container.querySelector('.chat-composer button') as HTMLButtonElement
    assert.equal(button.disabled, true, 'Submit button should be disabled when supportsChat is false')

    const form = container.querySelector('.chat-composer') as HTMLFormElement
    fireEvent.submit(form)
    assert.equal(submitted, false, 'Form submit must be prevented')

    const note = container.querySelector('.composer-note')
    assert.ok(note?.textContent?.includes('Chat generation is not supported by Custom_runtime.'))

    cleanup()
  })

  // 7. ChatInputArea: disables input and surfaces note when supportsChatStream is false
  await t.test('7. ChatInputArea disables input and displays notice when supportsChatStream is false', () => {
    let submitted = false
    const { container } = render(
      React.createElement(ChatInputArea, {
        message: 'Draft message',
        setMessage: () => {},
        selectedModel: 'llama3.2:3b',
        modelsLoading: false,
        sending: false,
        runtime: 'custom_runtime',
        supportsChat: true,
        supportsChatStream: false,
        onSubmit: (e) => {
          e.preventDefault()
          submitted = true
        },
      }),
    )

    const input = container.querySelector('.chat-composer input') as HTMLInputElement
    assert.equal(input.disabled, true, 'Input should be disabled when supportsChatStream is false')
    assert.equal(input.placeholder, 'Streaming is not supported by Custom_runtime')

    const button = container.querySelector('.chat-composer button') as HTMLButtonElement
    assert.equal(button.disabled, true, 'Submit button should be disabled when supportsChatStream is false')

    const form = container.querySelector('.chat-composer') as HTMLFormElement
    fireEvent.submit(form)
    assert.equal(submitted, false, 'Form submit must be prevented')

    const note = container.querySelector('.composer-note')
    assert.ok(note?.textContent?.includes('Streaming chat is not supported by Custom_runtime.'))

    cleanup()
  })

  // 8. ChatMessageList: surfaces capability notice when supportsChat is false
  await t.test('8. ChatMessageList surfaces capability notices when supportsChat is false', () => {
    const { container, rerender } = render(
      React.createElement(ChatMessageList, {
        modelsLoading: false,
        modelsError: '',
        hasModels: true,
        messagesLoading: false,
        messages: [],
        selectedModel: 'llama3.2:3b',
        sending: false,
        error: '',
        runtime: 'cloud_engine',
        supportsChat: false,
        onSelectSuggestion: () => {},
        onStop: () => {},
        onRetry: () => {},
      }),
    )

    assert.ok(container.textContent?.includes('Chat generation is not supported by Cloud_engine.'))

    // With messages present:
    rerender(
      React.createElement(ChatMessageList, {
        modelsLoading: false,
        modelsError: '',
        hasModels: true,
        messagesLoading: false,
        messages: [
          { id: '1', role: 'user', content: 'Historic prompt', status: 'completed' },
        ],
        selectedModel: 'llama3.2:3b',
        sending: false,
        error: '',
        runtime: 'cloud_engine',
        supportsChat: false,
        onSelectSuggestion: () => {},
        onStop: () => {},
        onRetry: () => {},
      }),
    )

    const banner = container.querySelector('.capability-notice')
    assert.ok(banner)
    assert.ok(banner.textContent?.includes('Chat generation is not supported by Cloud_engine.'))

    cleanup()
  })

  // 9. DashboardView: renders active runtime label dynamically
  await t.test('9. DashboardView renders active runtime label dynamically', () => {
    // 1. Connected Ollama
    const { container, rerender } = render(
      React.createElement(DashboardView, {
        onNavigate: () => {},
        runtimeStatus: {
          runtime: 'ollama',
          status: 'connected',
          model_count: 3,
          capabilities: DEFAULT_OLLAMA_CAPABILITIES,
        },
      }),
    )

    const cards = container.querySelectorAll('.overview-card')
    assert.ok(cards.length >= 2)
    assert.equal(cards[1].querySelector('.metric-value')?.textContent, 'Ollama')

    // 2. Connected alternative runtime
    rerender(
      React.createElement(DashboardView, {
        onNavigate: () => {},
        runtimeStatus: {
          runtime: 'vllm',
          status: 'connected',
          model_count: 5,
          capabilities: {
            ...DEFAULT_RUNTIME_CAPABILITIES,
            supports_chat: true,
            supports_chat_stream: true,
          },
        },
      }),
    )

    assert.equal(cards[1].querySelector('.metric-value')?.textContent, 'Vllm')

    // 3. Disconnected runtime preserves runtime identity and displays Disconnected status
    rerender(
      React.createElement(DashboardView, {
        onNavigate: () => {},
        runtimeStatus: {
          runtime: 'vllm',
          status: 'disconnected',
          model_count: 0,
          capabilities: DEFAULT_RUNTIME_CAPABILITIES,
        },
      }),
    )

    assert.equal(cards[1].querySelector('.metric-value')?.textContent, 'Vllm')
    assert.equal(cards[1].querySelector('.metric-detail')?.textContent, 'Disconnected')

    // 4. OpenAI-Compatible runtime displays "OpenAI-Compatible"
    rerender(
      React.createElement(DashboardView, {
        onNavigate: () => {},
        runtimeStatus: {
          runtime: 'openai_compatible',
          status: 'connected',
          model_count: 2,
          capabilities: {
            ...DEFAULT_RUNTIME_CAPABILITIES,
            supports_chat: true,
            supports_chat_stream: true,
          },
        },
      }),
    )

    assert.equal(cards[1].querySelector('.metric-value')?.textContent, 'OpenAI-Compatible')
    assert.equal(cards[1].querySelector('.metric-detail')?.textContent, 'Connected')

    cleanup()
  })

  // 10. Sidebar renders OpenAI-Compatible dynamically
  await t.test('10. Sidebar renders OpenAI-Compatible dynamically', () => {
    // 1. Connected
    const { container, rerender } = render(
      React.createElement(Sidebar, {
        activeView: 'Dashboard',
        onNavigate: () => {},
        runtimeStatus: {
          runtime: 'openai_compatible',
          status: 'connected',
          model_count: 1,
          capabilities: DEFAULT_RUNTIME_CAPABILITIES,
        },
      }),
    )

    const runtimeCard = container.querySelector('.runtime-card')
    assert.ok(runtimeCard)
    assert.ok(runtimeCard.textContent?.includes('OpenAI-Compatible connected'))
    assert.ok(runtimeCard.textContent?.includes('1 installed model detected.'))

    // 2. Disconnected
    rerender(
      React.createElement(Sidebar, {
        activeView: 'Dashboard',
        onNavigate: () => {},
        runtimeStatus: {
          runtime: 'openai_compatible',
          status: 'disconnected',
          model_count: 0,
          capabilities: DEFAULT_RUNTIME_CAPABILITIES,
        },
      }),
    )

    assert.ok(runtimeCard.textContent?.includes('OpenAI-Compatible disconnected'))
    assert.ok(runtimeCard.textContent?.includes('Start OpenAI-Compatible and the OpenModelHub backend to reconnect.'))

    cleanup()
  })

  // 11. Statusbar renders OpenAI-Compatible dynamically
  await t.test('11. Statusbar renders OpenAI-Compatible dynamically', () => {
    // 1. Connected
    const { container, rerender } = render(
      React.createElement(Statusbar, {
        runtimeStatus: {
          runtime: 'openai_compatible',
          status: 'connected',
          model_count: 3,
          capabilities: DEFAULT_RUNTIME_CAPABILITIES,
        },
      }),
    )

    const statusbar = container.querySelector('.statusbar')
    assert.ok(statusbar)
    assert.ok(statusbar.textContent?.includes('Connected to OpenAI-Compatible · 3 models available'))

    // 2. Disconnected
    rerender(
      React.createElement(Statusbar, {
        runtimeStatus: {
          runtime: 'openai_compatible',
          status: 'disconnected',
          model_count: 0,
          capabilities: DEFAULT_RUNTIME_CAPABILITIES,
        },
      }),
    )

    assert.ok(statusbar.textContent?.includes('OpenAI-Compatible disconnected · Start OpenAI-Compatible to connect'))

    cleanup()
  })

  // 12. Chat components remain capability-driven and interactive for OpenAI-Compatible
  await t.test('12. ChatInputArea remains enabled and displays OpenAI-Compatible composer note', () => {
    const { container } = render(
      React.createElement(ChatInputArea, {
        message: 'Hello',
        setMessage: () => {},
        onSubmit: () => {},
        modelsLoading: false,
        sending: false,
        selectedModel: 'llama3.2',
        runtime: 'openai_compatible',
        supportsChat: true,
        supportsChatStream: true,
      }),
    )

    const input = container.querySelector('input') as HTMLInputElement
    assert.ok(input)
    assert.equal(input.disabled, false)

    const composerNote = container.querySelector('.composer-note')
    assert.ok(composerNote)
    assert.ok(composerNote.textContent?.includes('Using llama3.2 through your local OpenAI-Compatible runtime.'))

    cleanup()
  })

  // 13. formatRuntimeName utility returns expected display names
  await t.test('13. formatRuntimeName formats openai_compatible and unknown runtimes correctly', () => {
    assert.equal(formatRuntimeName('openai_compatible'), 'OpenAI-Compatible')
    assert.equal(formatRuntimeName('openai-compatible'), 'OpenAI-Compatible')
    assert.equal(formatRuntimeName('ollama'), 'Ollama')
    assert.equal(formatRuntimeName(null), 'Runtime')
    assert.equal(formatRuntimeName(''), 'Runtime')
    assert.equal(formatRuntimeName('vllm'), 'Vllm')
    assert.equal(formatRuntimeName('cloud_engine'), 'Cloud_engine')
  })
})
