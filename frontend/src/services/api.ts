import type {
  ActivePullJobsResponse,
  AuthLogoutResponse,
  AuthRotateResponse,
  AuthSessionResponse,
  AuthStatusResponse,
  ChatMessage,
  ChatResponse,
  ConversationDetail,
  ConversationSummary,
  ModelListResponse,
  ModelPullJob,
  OperationCancelResponse,
  RegistryListResponse,
  RuntimeSettingsResponse,
  RuntimeSettingsTestRequest,
  RuntimeSettingsTestResponse,
  RuntimeSettingsUpdateRequest,
  RuntimeStatus,
  StreamChatParams,
} from '../types'
import { consumeSSEStream, type SSECallbacks } from '../utils/sse.ts'

export const API_BASE_URL = ''

export type ApiErrorKind =
  | 'unauthorized'
  | 'forbidden'
  | 'unavailable'
  | 'network'
  | 'http_error'

export class ApiError extends Error {
  readonly kind: ApiErrorKind
  readonly status: number | null
  readonly errorCode: string | null

  constructor(
    message: string,
    kind: ApiErrorKind,
    status: number | null,
    errorCode: string | null = null,
  ) {
    super(message)
    this.name = 'ApiError'
    this.kind = kind
    this.status = status
    this.errorCode = errorCode
  }
}

export function isApiError(error: unknown): error is ApiError {
  return error instanceof ApiError
}

export function isUnauthorizedError(error: unknown): boolean {
  return error instanceof ApiError && error.kind === 'unauthorized'
}

export function isUnavailableError(error: unknown): boolean {
  return (
    error instanceof ApiError &&
    (error.kind === 'unavailable' || error.kind === 'network')
  )
}

type UnauthorizedHandler = (reason: string) => void

let unauthorizedHandler: UnauthorizedHandler | null = null

export function registerUnauthorizedHandler(
  handler: UnauthorizedHandler | null,
): void {
  unauthorizedHandler = handler
}

async function safeReadJson(response: Response): Promise<unknown> {
  try {
    if (typeof response.json === 'function') {
      return await response.json()
    }
  } catch {
    return null
  }
  return null
}

function extractApiErrorCode(data: unknown): string | null {
  if (!data || typeof data !== 'object') {
    return null
  }
  const code = (data as Record<string, unknown>).error_code
  return typeof code === 'string' && code.trim() ? code : null
}

function throwForFailedResponse(
  response: Response,
  errorData: unknown,
  fallbackMessage: string,
  notifyOn401 = true,
): never {
  const status = typeof response.status === 'number' ? response.status : null
  const errorCode = extractApiErrorCode(errorData)

  if (status === 401) {
    const message = extractApiErrorMessage(
      errorData,
      'Authentication required or session expired.',
    )
    if (notifyOn401 && unauthorizedHandler) {
      unauthorizedHandler(message)
    }
    throw new ApiError(message, 'unauthorized', 401, errorCode)
  }

  if (status === 403) {
    const message = extractApiErrorMessage(
      errorData,
      'Request blocked by backend security policy (HTTP 403).',
    )
    throw new ApiError(message, 'forbidden', 403, errorCode)
  }

  if (status === 503 || status === 502 || status === 504) {
    const message = extractApiErrorMessage(
      errorData,
      `Backend authentication or runtime service is temporarily unavailable (${status}).`,
    )
    throw new ApiError(message, 'unavailable', status, errorCode)
  }

  const message = extractApiErrorMessage(errorData, fallbackMessage)
  throw new ApiError(message, 'http_error', status, errorCode)
}

async function performFetch(
  input: string,
  init: RequestInit = {},
): Promise<Response> {
  try {
    return await fetch(input, {
      ...init,
      method: init.method ?? 'GET',
      credentials: 'same-origin',
    })
  } catch (err: unknown) {
    if (err instanceof Error && err.name === 'AbortError') {
      throw err
    }
    throw new ApiError(
      'Unable to reach the OpenModelHub backend. Verify the local backend server is running.',
      'network',
      null,
    )
  }
}

export async function fetchAuthStatus(
  signal?: AbortSignal,
): Promise<AuthStatusResponse> {
  const response = await performFetch(`${API_BASE_URL}/api/auth/status`, {
    method: 'GET',
    cache: 'no-store',
    signal,
  })
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      `Failed to check authentication status: ${response.status}`,
      false,
    )
  }
  return data as AuthStatusResponse
}

export async function createAuthSession(
  token: string,
): Promise<AuthSessionResponse> {
  const response = await performFetch(`${API_BASE_URL}/api/auth/session`, {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ token }),
  })
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      `Authentication failed (${response.status}).`,
      false,
    )
  }
  return data as AuthSessionResponse
}

export async function logoutAuthSessions(): Promise<AuthLogoutResponse> {
  const response = await performFetch(`${API_BASE_URL}/api/auth/logout`, {
    method: 'POST',
    cache: 'no-store',
  })
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      `Logout failed (${response.status}).`,
      true,
    )
  }
  return data as AuthLogoutResponse
}

export async function rotateOwnerToken(
  currentToken: string,
): Promise<AuthRotateResponse> {
  const response = await performFetch(`${API_BASE_URL}/api/auth/rotate`, {
    method: 'POST',
    cache: 'no-store',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ current_token: currentToken }),
  })
  const data = await safeReadJson(response)
  if (!response.ok) {
    const detail = extractApiErrorMessage(data, '')
    // Current-token confirmation failure leaves the session intact;
    // expired/missing session 401 should still trigger global session lock.
    const isConfirmationFailure =
      response.status === 401 &&
      detail.toLowerCase().includes('current owner token confirmation failed')
    throwForFailedResponse(
      response,
      data,
      `Token rotation failed (${response.status}).`,
      !isConfirmationFailure,
    )
  }
  return data as AuthRotateResponse
}

export async function fetchRuntimeStatus(): Promise<RuntimeStatus> {
  const response = await performFetch(`${API_BASE_URL}/api/runtime/status`)
  if (!response.ok) {
    const errorData = await safeReadJson(response)
    throwForFailedResponse(
      response,
      errorData,
      `Runtime check failed: ${response.status}`,
    )
  }
  return response.json()
}

export async function syncRegistryModels(): Promise<{
  runtime: string
  discovered: number
  models_created: number
  installations_created: number
  installations_updated: number
}> {
  const response = await performFetch(`${API_BASE_URL}/api/registry/sync`, {
    method: 'POST',
  })
  if (!response.ok) {
    const errorData = await safeReadJson(response)
    throwForFailedResponse(
      response,
      errorData,
      'Could not synchronize installed models with the registry.',
    )
  }
  return response.json()
}

export const syncOllamaModels = syncRegistryModels

export async function fetchRegistryModels(): Promise<RegistryListResponse> {
  const response = await performFetch(`${API_BASE_URL}/api/registry/models`)
  if (!response.ok) {
    const errorData = await safeReadJson(response)
    throwForFailedResponse(
      response,
      errorData,
      'Could not load models from the registry.',
    )
  }
  return response.json()
}

export async function fetchInstalledModels(): Promise<ModelListResponse> {
  const response = await performFetch(`${API_BASE_URL}/api/models`)
  if (!response.ok) {
    const errorData = await safeReadJson(response)
    throwForFailedResponse(
      response,
      errorData,
      'Could not retrieve installed models.',
    )
  }
  return response.json()
}

export async function startModelPull(model: string): Promise<ModelPullJob> {
  const response = await performFetch(`${API_BASE_URL}/api/models/pull`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ model }),
  })
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      'Could not start the model download.',
    )
  }
  return data as ModelPullJob
}

export async function fetchModelPullStatus(jobId: string): Promise<ModelPullJob> {
  const response = await performFetch(
    `${API_BASE_URL}/api/models/pull/${encodeURIComponent(jobId)}`,
  )
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      'Could not retrieve download progress.',
    )
  }
  return data as ModelPullJob
}

export async function fetchActiveModelPull(): Promise<ActivePullJobsResponse> {
  const response = await performFetch(`${API_BASE_URL}/api/models/pull/active`)
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      'Could not retrieve active downloads.',
    )
  }
  return data as ActivePullJobsResponse
}

export async function deleteModel(model: string): Promise<{
  status: string
  model: string
  message: string
}> {
  const response = await performFetch(`${API_BASE_URL}/api/models/delete`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ model }),
  })
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      'Could not remove the model.',
    )
  }
  return data as { status: string; model: string; message: string }
}

export async function sendChatMessage(params: {
  model: string
  message?: string
  messages?: ChatMessage[]
  temperature?: number
  max_tokens?: number
  system_prompt?: string
}): Promise<ChatResponse> {
  const payload: Record<string, unknown> = {
    model: params.model,
  }

  if (params.messages && params.messages.length > 0) {
    payload.messages = params.messages
  } else if (params.message) {
    payload.message = params.message
  }

  if (params.temperature !== undefined) {
    payload.temperature = params.temperature
  }
  if (params.max_tokens !== undefined) {
    payload.max_tokens = params.max_tokens
  }
  if (params.system_prompt !== undefined && params.system_prompt.trim()) {
    payload.system_prompt = params.system_prompt.trim()
  }

  const response = await performFetch(`${API_BASE_URL}/api/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      'The model request failed.',
    )
  }
  return data as ChatResponse
}

export async function fetchConversations(model?: string): Promise<ConversationSummary[]> {
  const url = model
    ? `${API_BASE_URL}/api/conversations?model=${encodeURIComponent(model)}`
    : `${API_BASE_URL}/api/conversations`
  const response = await performFetch(url)
  if (!response.ok) {
    const errorData = await safeReadJson(response)
    throwForFailedResponse(
      response,
      errorData,
      `Failed to fetch conversations: ${response.status}`,
    )
  }
  return response.json()
}

export async function fetchConversation(
  conversationId: string,
  signal?: AbortSignal,
): Promise<ConversationDetail> {
  const response = await performFetch(
    `${API_BASE_URL}/api/conversations/${encodeURIComponent(conversationId)}`,
    { signal },
  )
  if (!response.ok) {
    const errorData = await safeReadJson(response)
    throwForFailedResponse(
      response,
      errorData,
      `Failed to fetch conversation: ${response.status}`,
    )
  }
  return response.json()
}

export async function createConversation(
  model: string,
  title?: string,
): Promise<ConversationSummary> {
  const body: Record<string, string> = { model }
  if (title && title.trim()) {
    body.title = title.trim()
  }
  const response = await performFetch(`${API_BASE_URL}/api/conversations`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      `Failed to create conversation: ${response.status}`,
    )
  }
  return data as ConversationSummary
}

export async function renameConversation(
  conversationId: string,
  title: string,
): Promise<ConversationSummary> {
  const response = await performFetch(
    `${API_BASE_URL}/api/conversations/${encodeURIComponent(conversationId)}`,
    {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title: title.trim() }),
    },
  )
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      `Failed to rename conversation: ${response.status}`,
    )
  }
  return data as ConversationSummary
}

export async function deleteConversation(
  conversationId: string,
  force = false,
): Promise<{ deleted: boolean; id: string }> {
  const url = force
    ? `${API_BASE_URL}/api/conversations/${encodeURIComponent(conversationId)}?force=true`
    : `${API_BASE_URL}/api/conversations/${encodeURIComponent(conversationId)}`
  const response = await performFetch(url, {
    method: 'DELETE',
  })
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      `Failed to delete conversation: ${response.status}`,
    )
  }
  return data as { deleted: boolean; id: string }
}

export async function cancelGenerationOperation(
  conversationId: string,
  operationId: string,
): Promise<OperationCancelResponse> {
  const response = await performFetch(
    `${API_BASE_URL}/api/conversations/${encodeURIComponent(conversationId)}/operations/${encodeURIComponent(operationId)}/cancel`,
    {
      method: 'POST',
    },
  )
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      `Failed to cancel operation: ${response.status}`,
    )
  }
  return data as OperationCancelResponse
}

export async function streamChatMessage(
  params: StreamChatParams,
  callbacks: SSECallbacks,
  signal?: AbortSignal,
): Promise<void> {
  const payload: Record<string, unknown> = {
    model: params.model,
  }

  if (params.messages && params.messages.length > 0) {
    payload.messages = params.messages
  } else if (params.message) {
    payload.message = params.message
  }

  if (params.temperature !== undefined) {
    payload.temperature = params.temperature
  }
  if (params.max_tokens !== undefined) {
    payload.max_tokens = params.max_tokens
  }
  if (params.system_prompt !== undefined && params.system_prompt.trim()) {
    payload.system_prompt = params.system_prompt.trim()
  }
  if (params.conversation_id) {
    payload.conversation_id = params.conversation_id
  }
  if (params.operation_id) {
    payload.operation_id = params.operation_id
  }
  if (params.retry_user_message_id) {
    payload.retry_user_message_id = params.retry_user_message_id
  }

  const response = await performFetch(`${API_BASE_URL}/api/chat/stream`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
    signal,
  })

  if (!response.ok) {
    const errorData = await safeReadJson(response)
    throwForFailedResponse(
      response,
      errorData,
      `Stream request failed: ${response.status}`,
    )
  }

  if (!response.body) {
    throw new Error('ReadableStream not supported by response body.')
  }

  await consumeSSEStream(response.body.getReader(), callbacks)
}

function extractApiErrorMessage(data: unknown, fallback: string): string {
  if (!data || typeof data !== 'object') {
    return fallback
  }
  const record = data as Record<string, unknown>
  if (typeof record.detail === 'string' && record.detail.trim()) {
    return record.detail
  }
  if (Array.isArray(record.detail) && record.detail.length > 0) {
    const messages = record.detail
      .map((item) => {
        if (typeof item === 'string') return item
        if (
          item &&
          typeof item === 'object' &&
          typeof (item as Record<string, unknown>).msg === 'string'
        ) {
          return (item as Record<string, unknown>).msg as string
        }
        return null
      })
      .filter((m): m is string => Boolean(m))
    if (messages.length > 0) {
      return messages.join('; ')
    }
  }
  if (typeof record.diagnostic === 'string' && record.diagnostic.trim()) {
    return record.diagnostic
  }
  return fallback
}

export async function fetchRuntimeSettings(): Promise<RuntimeSettingsResponse> {
  const response = await performFetch(`${API_BASE_URL}/api/settings/runtime`)
  if (!response.ok) {
    const errorData = await safeReadJson(response)
    throwForFailedResponse(
      response,
      errorData,
      `Failed to fetch runtime settings: ${response.status}`,
    )
  }
  return response.json()
}

export async function testRuntimeSettings(
  payload: RuntimeSettingsTestRequest,
): Promise<RuntimeSettingsTestResponse> {
  const response = await performFetch(`${API_BASE_URL}/api/settings/runtime/test`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      `Runtime connection test failed: ${response.status}`,
    )
  }
  return data as RuntimeSettingsTestResponse
}

export async function saveRuntimeSettings(
  payload: RuntimeSettingsUpdateRequest,
): Promise<RuntimeSettingsResponse> {
  const response = await performFetch(`${API_BASE_URL}/api/settings/runtime`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  const data = await safeReadJson(response)
  if (!response.ok) {
    throwForFailedResponse(
      response,
      data,
      `Failed to save runtime settings: ${response.status}`,
    )
  }
  return data as RuntimeSettingsResponse
}
