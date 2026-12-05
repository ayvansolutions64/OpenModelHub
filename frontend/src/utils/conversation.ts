import type { ChatMessage, ConversationSummary } from '../types'

/**
 * Generate a standard UUIDv4 operation identifier for persistent streaming.
 */
export function generateOperationId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID()
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0
    const v = c === 'x' ? r : (r & 0x3) | 0x8
    return v.toString(16)
  })
}

/**
 * Filter conversations belonging strictly to a specific model, ordered by last active descending.
 */
export function filterConversationsByModel(
  conversations: ConversationSummary[],
  model: string,
): ConversationSummary[] {
  if (!model) return []
  return conversations
    .filter((c) => c.model === model)
    .sort((a, b) => new Date(b.updated_at).getTime() - new Date(a.updated_at).getTime())
}

/**
 * Find the active conversation for a model, prioritizing preferred ID if still valid,
 * otherwise selecting the most recent conversation for that model.
 */
export function findActiveConversation(
  conversations: ConversationSummary[],
  model: string,
  preferredId?: string | null,
): ConversationSummary | undefined {
  const modelConversations = filterConversationsByModel(conversations, model)
  if (modelConversations.length === 0) return undefined

  if (preferredId) {
    const matched = modelConversations.find((c) => c.id === preferredId)
    if (matched) return matched
  }

  return modelConversations[0]
}

const STORAGE_PREFIX = 'openmodelhub_active_conv_'

export function getStoredActiveConversationId(model: string): string | null {
  if (!model || typeof window === 'undefined' || !window.localStorage) return null
  try {
    return window.localStorage.getItem(`${STORAGE_PREFIX}${model}`)
  } catch {
    return null
  }
}

export function setStoredActiveConversationId(model: string, id: string | null): void {
  if (!model || typeof window === 'undefined' || !window.localStorage) return
  try {
    if (id) {
      window.localStorage.setItem(`${STORAGE_PREFIX}${model}`, id)
    } else {
      window.localStorage.removeItem(`${STORAGE_PREFIX}${model}`)
    }
  } catch {
    // Ignore storage quota or access errors
  }
}

/**
 * Prepare conversation history and extract the target user message ID for persistent retry.
 */
export function prepareRetryPayload(history: ChatMessage[]): {
  retryUserMessageId?: string
  retryHistory: ChatMessage[]
  canRetry: boolean
} {
  const { retryHistory, canRetry } = prepareRetryHistory(history)
  if (!canRetry || retryHistory.length === 0) {
    return { retryHistory, canRetry: false }
  }

  const lastUserMsg = retryHistory[retryHistory.length - 1]
  return {
    retryUserMessageId: lastUserMsg.id,
    retryHistory,
    canRetry: true,
  }
}

/**
 * Append a newly submitted user message to conversation history.
 */
export function buildConversationPayload(
  history: ChatMessage[],
  newPrompt: string,
): { updatedHistory: ChatMessage[]; isValid: boolean } {
  const content = newPrompt.trim()
  if (!content) {
    return { updatedHistory: history, isValid: false }
  }

  const updatedHistory: ChatMessage[] = [
    ...history,
    { role: 'user', content },
  ]
  return { updatedHistory, isValid: true }
}

/**
 * Get the conversation history associated with a specific model.
 */
export function getModelConversation(
  conversations: Record<string, ChatMessage[]>,
  model: string,
): ChatMessage[] {
  if (!model) return []
  return conversations[model] ?? []
}

/**
 * Return an updated conversations map preserving isolation per model.
 */
export function updateModelConversation(
  conversations: Record<string, ChatMessage[]>,
  model: string,
  messages: ChatMessage[],
): Record<string, ChatMessage[]> {
  if (!model) return conversations
  return {
    ...conversations,
    [model]: messages,
  }
}

/**
 * Prepare a sanitized conversation history to send to the backend model.
 *
 * Rules:
 * - Excludes assistant messages that were cancelled, errored, or still streaming.
 * - Retains assistant messages that are completed (or have no status for backward compatibility).
 * - Retains valid user and system messages.
 * - Strips frontend-only metadata so the payload is clean for the API.
 */
export function prepareModelContext(history: ChatMessage[]): ChatMessage[] {
  return history
    .filter((msg) => {
      const content = msg.content.trim()
      if (!content) return false

      if (msg.role === 'assistant') {
        if (
          msg.status === 'cancelled' ||
          msg.status === 'error' ||
          msg.status === 'streaming'
        ) {
          return false
        }
        return true
      }

      return true
    })
    .map((msg) => ({
      role: msg.role,
      content: msg.content.trim(),
    }))
}

/**
 * Sanitize conversation history for an idempotent retry.
 *
 * Removes any trailing assistant message that is incomplete (cancelled, error, streaming),
 * ensuring the retry targets the last user prompt without duplicating it.
 */
export function prepareRetryHistory(history: ChatMessage[]): {
  retryHistory: ChatMessage[]
  canRetry: boolean
} {
  const trimmed = [...history]

  if (
    trimmed.length > 0 &&
    trimmed[trimmed.length - 1].role === 'assistant'
  ) {
    const lastMsg = trimmed[trimmed.length - 1]
    if (
      lastMsg.status === 'cancelled' ||
      lastMsg.status === 'error' ||
      lastMsg.status === 'streaming'
    ) {
      trimmed.pop()
    }
  }

  if (trimmed.length === 0 || trimmed[trimmed.length - 1].role !== 'user') {
    return { retryHistory: history, canRetry: false }
  }

  return { retryHistory: trimmed, canRetry: true }
}
