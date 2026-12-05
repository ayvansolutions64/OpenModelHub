import { useCallback, useEffect, useRef, useState, type MutableRefObject } from 'react'
import {
  cancelGenerationOperation,
  streamChatMessage,
} from '../services/api'
import type { ChatMessage } from '../types'
import {
  generateOperationId,
  prepareModelContext,
  prepareRetryPayload,
} from '../utils/conversation'

export interface UseChatStreamOptions {
  selectedModel: string
  currentConversationId: string | null
  activeConversationIdRef: MutableRefObject<string | null>
  messages: ChatMessage[]
  setMessages: (action: ChatMessage[] | ((prev: ChatMessage[]) => ChatMessage[])) => void
  ensureConversation: (model: string) => Promise<string>
  reconcileConversationMetadata: (conversationId: string) => Promise<void>
  temperature: number
  maxTokens: number
  systemPrompt: string
}

export interface UseChatStreamReturn {
  sending: boolean
  streamError: string
  setStreamError: (error: string) => void
  submitMessage: (userPrompt: string) => Promise<void>
  retryLastMessage: () => Promise<void>
  stopGeneration: () => Promise<void>
  abortActiveGeneration: (options?: { notifyBackend?: boolean }) => void
}

export function useChatStream(options: UseChatStreamOptions): UseChatStreamReturn {
  const {
    selectedModel,
    currentConversationId,
    activeConversationIdRef,
    messages,
    setMessages,
    ensureConversation,
    reconcileConversationMetadata,
    temperature,
    maxTokens,
    systemPrompt,
  } = options

  const [sending, setSending] = useState(false)
  const [streamError, setStreamError] = useState('')

  // Mutable generation tracking refs
  const abortControllerRef = useRef<AbortController | null>(null)
  const activeGenerationIdRef = useRef<number>(0)
  const activeOperationIdRef = useRef<string | null>(null)

  // Internal stream executor
  const executeStream = useCallback(
    async (streamOpts: {
      conversationId: string
      userPrompt?: string
      retryUserMessageId?: string
      currentHistory: ChatMessage[]
    }): Promise<void> => {
      const { conversationId, userPrompt, retryUserMessageId, currentHistory } = streamOpts
      setSending(true)
      setStreamError('')

      const controller = new AbortController()
      abortControllerRef.current = controller

      const streamModel = selectedModel
      const generationId = ++activeGenerationIdRef.current
      const operationId = generateOperationId()
      activeOperationIdRef.current = operationId
      activeConversationIdRef.current = conversationId

      // Append assistant placeholder with streaming status
      const streamingPlaceholderHistory: ChatMessage[] = [
        ...currentHistory,
        { role: 'assistant', content: '', status: 'streaming' },
      ]
      setMessages(streamingPlaceholderHistory)

      // Prepare clean model context
      const modelContext = prepareModelContext(currentHistory)

      let accumulatedText = ''

      try {
        await streamChatMessage(
          {
            model: streamModel,
            messages: modelContext,
            message: userPrompt,
            conversation_id: conversationId,
            operation_id: operationId,
            retry_user_message_id: retryUserMessageId,
            temperature,
            max_tokens: maxTokens,
            system_prompt: systemPrompt,
          },
          {
            onDelta: (delta: string) => {
              if (
                controller.signal.aborted ||
                activeGenerationIdRef.current !== generationId ||
                activeConversationIdRef.current !== conversationId
              ) {
                return
              }
              accumulatedText += delta
              setMessages((prev) => {
                const updated = [...prev]
                const lastIndex = updated.length - 1
                if (lastIndex >= 0 && updated[lastIndex].role === 'assistant') {
                  updated[lastIndex] = {
                    ...updated[lastIndex],
                    content: accumulatedText,
                    status: 'streaming',
                  }
                }
                return updated
              })
            },
            onDone: () => {
              if (
                controller.signal.aborted ||
                activeGenerationIdRef.current !== generationId ||
                activeConversationIdRef.current !== conversationId
              ) {
                return
              }
              setSending(false)
              abortControllerRef.current = null
              activeOperationIdRef.current = null

              setMessages((prev) => {
                const updated = [...prev]
                const lastIndex = updated.length - 1
                if (lastIndex >= 0 && updated[lastIndex].role === 'assistant') {
                  updated[lastIndex] = {
                    ...updated[lastIndex],
                    content: accumulatedText,
                    status: 'completed',
                  }
                }
                return updated
              })

              // Reconcile conversation metadata (authoritative title, updated_at) from backend
              void reconcileConversationMetadata(conversationId)
            },
            onError: (errMsg: string) => {
              if (
                controller.signal.aborted ||
                activeGenerationIdRef.current !== generationId ||
                activeConversationIdRef.current !== conversationId
              ) {
                return
              }
              setStreamError(errMsg)
              setSending(false)
              abortControllerRef.current = null
              activeOperationIdRef.current = null

              setMessages((prev) => {
                const updated = [...prev]
                const lastIndex = updated.length - 1
                if (lastIndex >= 0 && updated[lastIndex].role === 'assistant') {
                  if (!accumulatedText.trim()) {
                    updated.pop()
                  } else {
                    updated[lastIndex] = {
                      ...updated[lastIndex],
                      content: accumulatedText,
                      status: 'error',
                    }
                  }
                }
                return updated
              })
            },
          },
          controller.signal,
        )

        if (controller.signal.aborted) {
          const abortErr = new Error('The user aborted a request.')
          abortErr.name = 'AbortError'
          throw abortErr
        }
      } catch (err: unknown) {
        if (
          activeGenerationIdRef.current !== generationId ||
          activeConversationIdRef.current !== conversationId
        ) {
          return
        }
        setSending(false)
        abortControllerRef.current = null
        activeOperationIdRef.current = null

        if (err instanceof Error && err.name === 'AbortError') {
          setMessages((prev) => {
            const updated = [...prev]
            const lastIndex = updated.length - 1
            if (lastIndex >= 0 && updated[lastIndex].role === 'assistant') {
              if (!accumulatedText.trim()) {
                updated.pop()
              } else {
                updated[lastIndex] = {
                  ...updated[lastIndex],
                  content: accumulatedText,
                  status: 'cancelled',
                }
              }
            }
            return updated
          })
          return
        }

        const errorMessage =
          err instanceof Error ? err.message : 'Streaming request failed.'
        setStreamError(errorMessage)
        setMessages((prev) => {
          const updated = [...prev]
          const lastIndex = updated.length - 1
          if (lastIndex >= 0 && updated[lastIndex].role === 'assistant') {
            if (!accumulatedText.trim()) {
              updated.pop()
            } else {
              updated[lastIndex] = {
                ...updated[lastIndex],
                content: accumulatedText,
                status: 'error',
              }
            }
          }
          return updated
        })
      }
    },
    [
      activeConversationIdRef,
      maxTokens,
      reconcileConversationMetadata,
      selectedModel,
      setMessages,
      systemPrompt,
      temperature,
    ],
  )

  // Submit new prompt
  const submitMessage = useCallback(
    async (userPrompt: string): Promise<void> => {
      const trimmed = userPrompt.trim()
      if (!trimmed || !selectedModel || sending) {
        return
      }

      let targetConvId = currentConversationId
      if (!targetConvId) {
        try {
          targetConvId = await ensureConversation(selectedModel)
        } catch {
          return
        }
      }

      const newHistory: ChatMessage[] = [
        ...messages,
        { role: 'user', content: trimmed },
      ]
      setMessages(newHistory)

      await executeStream({
        conversationId: targetConvId,
        userPrompt: trimmed,
        currentHistory: newHistory,
      })
    },
    [
      currentConversationId,
      ensureConversation,
      executeStream,
      messages,
      selectedModel,
      sending,
      setMessages,
    ],
  )

  // Idempotent retry of previous user turn
  const retryLastMessage = useCallback(
    async (): Promise<void> => {
      if (
        sending ||
        messages.length === 0 ||
        !selectedModel ||
        !currentConversationId
      ) {
        return
      }

      const { retryHistory, retryUserMessageId, canRetry } =
        prepareRetryPayload(messages)
      if (!canRetry) return

      setStreamError('')
      setMessages(retryHistory)

      await executeStream({
        conversationId: currentConversationId,
        retryUserMessageId,
        currentHistory: retryHistory,
      })
    },
    [
      currentConversationId,
      executeStream,
      messages,
      selectedModel,
      sending,
      setMessages,
    ],
  )

  // Stop active generation (local abort + backend cancellation notification)
  const stopGeneration = useCallback(
    async (): Promise<void> => {
      const opId = activeOperationIdRef.current
      const convId = currentConversationId

      if (abortControllerRef.current) {
        abortControllerRef.current.abort()
      }

      if (convId && opId) {
        try {
          await cancelGenerationOperation(convId, opId)
        } catch {
          // Best-effort cancellation: ignore errors if stream already finalized
        }
      }
    },
    [currentConversationId],
  )

  // Abort active generation synchronously (used on model/session switch or unmount)
  const abortActiveGeneration = useCallback(
    (abortOpts?: { notifyBackend?: boolean }): void => {
      if (!abortControllerRef.current && !sending) {
        return
      }

      // Invalidate current generation ID so late stream callbacks are rejected
      activeGenerationIdRef.current += 1

      const controller = abortControllerRef.current
      abortControllerRef.current = null

      if (controller) {
        controller.abort()
      }

      setSending(false)

      if (abortOpts?.notifyBackend) {
        const convId = currentConversationId
        const opId = activeOperationIdRef.current
        if (convId && opId) {
          void cancelGenerationOperation(convId, opId).catch(() => {})
        }
      }

      activeOperationIdRef.current = null
    },
    [currentConversationId, sending],
  )

  // Unmount cleanup
  useEffect(() => {
    return () => {
      activeGenerationIdRef.current += 1
      if (abortControllerRef.current) {
        abortControllerRef.current.abort()
        abortControllerRef.current = null
      }
    }
  }, [])

  return {
    sending,
    streamError,
    setStreamError,
    submitMessage,
    retryLastMessage,
    stopGeneration,
    abortActiveGeneration,
  }
}
