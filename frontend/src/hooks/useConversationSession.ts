import { useCallback, useEffect, useRef, useState, type MutableRefObject } from 'react'
import {
  createConversation,
  deleteConversation as deleteConversationApi,
  fetchConversation,
  fetchConversations,
  renameConversation as renameConversationApi,
} from '../services/api'
import type { ChatMessage, ConversationSummary } from '../types'
import {
  filterConversationsByModel,
  findActiveConversation,
  getStoredActiveConversationId,
  setStoredActiveConversationId,
} from '../utils/conversation'

export interface UseConversationSessionOptions {
  selectedModel: string
  initialMessages?: ChatMessage[]
  onMessagesChange?: (messages: ChatMessage[]) => void
  onBeforeLoad?: () => void
}

export interface UseConversationSessionReturn {
  // Session State
  conversations: ConversationSummary[]
  modelConversations: ConversationSummary[]
  currentConversationId: string | null
  currentConversation: ConversationSummary | undefined
  messages: ChatMessage[]
  messagesLoading: boolean
  isCreatingConversation: boolean
  sessionError: string

  // Mutable Synchronization Refs
  activeConversationIdRef: MutableRefObject<string | null>
  activeLoadSequenceRef: MutableRefObject<number>

  // Message Mutation Interface
  setMessages: (action: ChatMessage[] | ((prev: ChatMessage[]) => ChatMessage[])) => void
  setSessionError: (error: string) => void

  // Session Operations
  initialize: (model?: string) => Promise<void>
  loadConversation: (conversationId: string, modelOverride?: string) => Promise<void>
  switchToModel: (newModel: string) => Promise<void>
  createNewConversation: (model: string, title?: string) => Promise<ConversationSummary>
  ensureConversation: (model: string) => Promise<string>
  renameConversation: (conversationId: string, newTitle: string) => Promise<ConversationSummary>
  deleteConversation: (convId: string, isGenerating?: boolean) => Promise<void>
  reconcileConversationMetadata: (conversationId: string) => Promise<void>
  resetSessionState: () => void
}

export function useConversationSession(
  options: UseConversationSessionOptions,
): UseConversationSessionReturn {
  const { selectedModel, onMessagesChange, onBeforeLoad } = options

  // Persistent conversation session state
  const [conversations, setConversations] = useState<ConversationSummary[]>([])
  const [currentConversationId, setCurrentConversationId] = useState<string | null>(null)
  const [messagesLoading, setMessagesLoading] = useState(false)
  const [isCreatingConversation, setIsCreatingConversation] = useState(false)
  const [sessionError, setSessionError] = useState('')

  // Authoritative active-session message collection
  const [messages, setMessagesInternal] = useState<ChatMessage[]>(options.initialMessages ?? [])

  // Tracking refs to eliminate race conditions
  const activeConversationIdRef = useRef<string | null>(null)
  const activeLoadSequenceRef = useRef<number>(0)
  const isMountedRef = useRef<boolean>(true)

  useEffect(() => {
    isMountedRef.current = true
    return () => {
      isMountedRef.current = false
      activeLoadSequenceRef.current += 1
      activeConversationIdRef.current = null
    }
  }, [])

  // Synchronize authoritative messages state with external parent listener
  useEffect(() => {
    onMessagesChange?.(messages)
  }, [messages, onMessagesChange])

  // Message mutation interface
  const setMessages = useCallback(
    (action: ChatMessage[] | ((prev: ChatMessage[]) => ChatMessage[])) => {
      if (!isMountedRef.current) return
      setMessagesInternal(action)
    },
    [],
  )

  // Derived model-scoped conversation lists
  const modelConversations = filterConversationsByModel(conversations, selectedModel)
  const currentConversation = modelConversations.find((c) => c.id === currentConversationId)

  // Load conversation messages with stale-fetch protection
  const loadConversation = useCallback(
    async (conversationId: string, modelOverride?: string): Promise<void> => {
      onBeforeLoad?.()

      const loadSeq = ++activeLoadSequenceRef.current
      setMessagesLoading(true)
      setSessionError('')

      const effectiveModel = modelOverride ?? selectedModel

      try {
        const detail = await fetchConversation(conversationId)
        // Guard against stale response if user switched sessions or logged out
        if (!isMountedRef.current || activeLoadSequenceRef.current !== loadSeq) return

        setCurrentConversationId(conversationId)
        activeConversationIdRef.current = conversationId
        if (effectiveModel) {
          setStoredActiveConversationId(effectiveModel, conversationId)
        }

        const formatted: ChatMessage[] = detail.messages.map((m) => ({
          id: m.id,
          sequence_number: m.sequence_number,
          role: m.role,
          content: m.content,
          status: m.status,
          created_at: m.created_at,
        }))
        setMessages(formatted)
      } catch (err: unknown) {
        if (!isMountedRef.current || activeLoadSequenceRef.current !== loadSeq) return
        setSessionError(err instanceof Error ? err.message : 'Could not load conversation messages.')
      } finally {
        if (isMountedRef.current && activeLoadSequenceRef.current === loadSeq) {
          setMessagesLoading(false)
        }
      }
    },
    [onBeforeLoad, selectedModel, setMessages],
  )

  // Initialize conversations list and restore active session for initial model
  const initialize = useCallback(
    async (model?: string): Promise<void> => {
      const targetModel = model ?? selectedModel
      const initSeq = ++activeLoadSequenceRef.current
      try {
        const convsData = await fetchConversations()
        if (!isMountedRef.current || activeLoadSequenceRef.current !== initSeq) return
        setConversations(convsData)

        if (targetModel) {
          const storedId = getStoredActiveConversationId(targetModel)
          const active = findActiveConversation(convsData, targetModel, storedId)
          if (active) {
            const detail = await fetchConversation(active.id)
            if (!isMountedRef.current || activeLoadSequenceRef.current !== initSeq) return
            setCurrentConversationId(active.id)
            activeConversationIdRef.current = active.id
            setStoredActiveConversationId(targetModel, active.id)
            setMessages(
              detail.messages.map((m) => ({
                id: m.id,
                sequence_number: m.sequence_number,
                role: m.role,
                content: m.content,
                status: m.status,
                created_at: m.created_at,
              })),
            )
          } else {
            setCurrentConversationId(null)
            activeConversationIdRef.current = null
            setMessages([])
          }
        }
      } catch (err: unknown) {
        if (!isMountedRef.current || activeLoadSequenceRef.current !== initSeq) return
        setSessionError(err instanceof Error ? err.message : 'Could not load conversation history.')
      }
    },
    [selectedModel, setMessages],
  )

  // Model switch: restore active conversation for target model or clear session
  const switchToModel = useCallback(
    async (newModel: string): Promise<void> => {
      if (!newModel) {
        setCurrentConversationId(null)
        activeConversationIdRef.current = null
        setMessages([])
        return
      }

      const storedId = getStoredActiveConversationId(newModel)
      const active = findActiveConversation(conversations, newModel, storedId)
      if (active) {
        await loadConversation(active.id, newModel)
      } else {
        setCurrentConversationId(null)
        activeConversationIdRef.current = null
        setMessages([])
      }
    },
    [conversations, loadConversation, setMessages],
  )

  // Explicit New Chat creation
  const createNewConversation = useCallback(
    async (model: string, title = 'New Chat'): Promise<ConversationSummary> => {
      activeLoadSequenceRef.current += 1
      setIsCreatingConversation(true)
      setSessionError('')

      try {
        const newConv = await createConversation(model, title)
        setConversations((prev) => [newConv, ...prev.filter((c) => c.id !== newConv.id)])
        setCurrentConversationId(newConv.id)
        activeConversationIdRef.current = newConv.id
        setStoredActiveConversationId(model, newConv.id)
        setMessages([])
        return newConv
      } catch (err: unknown) {
        const msg = err instanceof Error ? err.message : 'Failed to create new conversation.'
        setSessionError(msg)
        throw err
      } finally {
        setIsCreatingConversation(false)
      }
    },
    [setMessages],
  )

  // Ensure active conversation exists before sending prompt
  const ensureConversation = useCallback(
    async (model: string): Promise<string> => {
      if (currentConversationId) {
        return currentConversationId
      }

      setIsCreatingConversation(true)
      setSessionError('')
      try {
        const newConv = await createConversation(model)
        setConversations((prev) => [newConv, ...prev.filter((c) => c.id !== newConv.id)])
        setCurrentConversationId(newConv.id)
        activeConversationIdRef.current = newConv.id
        setStoredActiveConversationId(model, newConv.id)
        return newConv.id
      } catch (err: unknown) {
        const msg = err instanceof Error ? err.message : 'Failed to initialize conversation session.'
        setSessionError(msg)
        throw err
      } finally {
        setIsCreatingConversation(false)
      }
    },
    [currentConversationId],
  )

  // Rename conversation
  const renameConversation = useCallback(
    async (conversationId: string, newTitle: string): Promise<ConversationSummary> => {
      const trimmed = newTitle.trim()
      if (!trimmed) {
        throw new Error('Conversation title cannot be blank.')
      }

      try {
        const updated = await renameConversationApi(conversationId, trimmed)
        setConversations((prev) =>
          prev.map((c) =>
            c.id === conversationId
              ? { ...c, title: updated.title, updated_at: updated.updated_at }
              : c,
          ),
        )
        return updated
      } catch (err: unknown) {
        const msg = err instanceof Error ? err.message : 'Failed to rename conversation.'
        setSessionError(msg)
        throw err
      }
    },
    [],
  )

  // Delete conversation with active-session fallback
  const deleteConversation = useCallback(
    async (convId: string, isGenerating = false): Promise<void> => {
      if (!convId) return

      if (isGenerating && currentConversationId === convId) {
        setSessionError('Cannot delete a conversation while generation is in progress.')
        return
      }

      try {
        await deleteConversationApi(convId)
        const remaining = conversations.filter((c) => c.id !== convId)
        setConversations(remaining)

        if (currentConversationId === convId) {
          setStoredActiveConversationId(selectedModel, null)
          const nextForModel = filterConversationsByModel(remaining, selectedModel)
          if (nextForModel.length > 0) {
            await loadConversation(nextForModel[0].id)
          } else {
            setCurrentConversationId(null)
            activeConversationIdRef.current = null
            setMessages([])
          }
        }
      } catch (err: unknown) {
        const msg = err instanceof Error ? err.message : 'Failed to delete conversation.'
        setSessionError(msg)
        throw err
      }
    },
    [conversations, currentConversationId, loadConversation, selectedModel, setMessages],
  )

  // Reconcile conversation metadata (title, updated_at) from backend after stream completion
  const reconcileConversationMetadata = useCallback(
    async (conversationId: string): Promise<void> => {
      const seq = activeLoadSequenceRef.current
      try {
        const updatedConv = await fetchConversation(conversationId)
        if (
          isMountedRef.current &&
          activeLoadSequenceRef.current === seq &&
          activeConversationIdRef.current === conversationId
        ) {
          setConversations((prev) =>
            prev.map((c) =>
              c.id === conversationId
                ? {
                    ...c,
                    title: updatedConv.title,
                    title_source: updatedConv.title_source,
                    updated_at: updatedConv.updated_at,
                  }
                : c,
            ),
          )
        }
      } catch {
        if (
          isMountedRef.current &&
          activeLoadSequenceRef.current === seq &&
          activeConversationIdRef.current === conversationId
        ) {
          setConversations((prev) =>
            prev.map((c) =>
              c.id === conversationId
                ? { ...c, updated_at: new Date().toISOString() }
                : c,
            ),
          )
        }
      }
    },
    [],
  )

  // Clear current active session state
  const resetSessionState = useCallback((): void => {
    activeLoadSequenceRef.current += 1
    activeConversationIdRef.current = null
    setConversations([])
    setCurrentConversationId(null)
    setMessages([])
    setSessionError('')
  }, [setMessages])

  return {
    conversations,
    modelConversations,
    currentConversationId,
    currentConversation,
    messages,
    messagesLoading,
    isCreatingConversation,
    sessionError,
    activeConversationIdRef,
    activeLoadSequenceRef,
    setMessages,
    setSessionError,
    initialize,
    loadConversation,
    switchToModel,
    createNewConversation,
    ensureConversation,
    renameConversation,
    deleteConversation,
    reconcileConversationMetadata,
    resetSessionState,
  }
}
