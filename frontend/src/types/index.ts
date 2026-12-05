import type { Dispatch, SetStateAction } from 'react'

export type View = 'Dashboard' | 'Model Library' | 'Chat' | 'Workspaces' | 'Settings'

export type NavigationItem = {
  label: View
  icon: string
}

export interface RuntimeCapabilities {
  supports_chat: boolean
  supports_chat_stream: boolean
  can_list_models: boolean
  can_pull_models: boolean
  can_delete_models: boolean
  has_byte_progress: boolean
}

export type RuntimeStatus = {
  runtime: string
  status: 'connected' | 'disconnected'
  model_count: number
  message?: string
  capabilities: RuntimeCapabilities
}

export type ChatRole = 'user' | 'assistant' | 'system'

export type MessageStatus = 'streaming' | 'completed' | 'cancelled' | 'error'

export type ChatMessage = {
  id?: string
  sequence_number?: number
  role: ChatRole
  content: string
  status?: MessageStatus
  created_at?: string
}

export type ConversationSummary = {
  id: string
  model: string
  title: string
  title_source?: 'default' | 'auto' | 'manual'
  created_at: string
  updated_at: string
}

export type MessageRecord = {
  id: string
  conversation_id: string
  sequence_number: number
  role: ChatRole
  content: string
  status: MessageStatus
  created_at: string
}

export type ConversationDetail = {
  id: string
  model: string
  title: string
  title_source?: 'default' | 'auto' | 'manual'
  created_at: string
  updated_at: string
  messages: MessageRecord[]
}

export type OperationCancelResponse = {
  cancelled: boolean
  operation_id: string
  status: string
}

export type StreamChatParams = {
  model: string
  message?: string
  messages?: ChatMessage[]
  temperature?: number
  max_tokens?: number
  system_prompt?: string
  conversation_id?: string
  operation_id?: string
  retry_user_message_id?: string
}

export type ModelDetails = {
  format?: string
  family?: string
  parameter_size?: string
  quantization_level?: string
  context_length?: number
  embedding_length?: number
}

export type InstalledModel = {
  name: string
  model: string
  digest?: string
  size: number
  modified_at?: string
  details?: ModelDetails
  capabilities?: string[]
}

export type ModelListResponse = {
  runtime: string
  models: InstalledModel[]
  count: number
}

export type RegistryInstallation = {
  id: number
  runtime: string
  runtime_model_id: string
  status: string
  metadata: {
    runtime?: string
    digest?: string
    size?: number
    modified_at?: string
    details?: ModelDetails
    capabilities?: string[]
  }
}

export type RegistryModel = {
  id: number
  canonical_name: string
  display_name: string
  source: string
  model_format: string | null
  description: string | null
  metadata: {
    runtime?: string
    digest?: string
    size?: number
    modified_at?: string
    details?: ModelDetails
    capabilities?: string[]
  }
  installations: RegistryInstallation[]
}

export type RegistryListResponse = {
  models: RegistryModel[]
  count: number
}

export type ModelPullJob = {
  id: string
  runtime?: string
  model: string
  status: 'queued' | 'downloading' | 'completed' | 'failed' | 'cancelled' | 'interrupted'
  progress: number
  completed_bytes: number
  total_bytes: number | null
  message: string
  error_message?: string | null
  created_at?: string
  updated_at?: string
  completed_at?: string | null
}

export type ActivePullJobsResponse = {
  active_job: ModelPullJob | null
  jobs: ModelPullJob[]
  count: number
}

export type ChatResponse = {
  model: string
  response?: string
  detail?: string
}

export type ChatViewProps = {
  selectedModel: string
  setSelectedModel: Dispatch<SetStateAction<string>>
  message: string
  setMessage: Dispatch<SetStateAction<string>>
  temperature: number
  setTemperature: Dispatch<SetStateAction<number>>
  maxTokens: number
  setMaxTokens: Dispatch<SetStateAction<number>>
  systemPrompt: string
  setSystemPrompt: Dispatch<SetStateAction<string>>
  showChatSettings: boolean
  setShowChatSettings: Dispatch<SetStateAction<boolean>>
  // Optional test harness compatibility
  messages?: ChatMessage[]
  setMessages?: Dispatch<SetStateAction<ChatMessage[]>>
  onMessagesChange?: (messages: ChatMessage[]) => void
  onUpdateModelConversation?: (model: string, action: SetStateAction<ChatMessage[]>) => void
  runtimeStatus?: RuntimeStatus
}

export type RuntimeConfigSource = 'default' | 'saved' | 'error'

export type DestinationClass = 'local' | 'private_network' | 'public_remote'

export interface SupportedRuntime {
  runtime_type: string
  default_base_url: string
}

export interface RuntimeSettingsResponse {
  runtime_type: string
  base_url: string
  connect_timeout_seconds: number
  request_timeout_seconds: number
  config_source: RuntimeConfigSource
  connected: boolean
  latency_ms: number | null
  diagnostic: string | null
  destination_class?: DestinationClass | null
  supported_runtimes?: SupportedRuntime[]
}

export interface RuntimeSettingsUpdateRequest {
  runtime_type: string
  base_url: string
  connect_timeout_seconds?: number
  request_timeout_seconds?: number
}

export interface RuntimeSettingsTestRequest {
  runtime_type: string
  base_url: string
  connect_timeout_seconds?: number
  request_timeout_seconds?: number
}

export type RuntimeSettingsTestResponse = {
  connected: boolean
  latency_ms: number | null
  diagnostic: string | null
  normalized_base_url: string
  destination_class?: DestinationClass | null
  error_code?: string | null
}

export type AuthMethod = 'session' | 'bearer'

export type AuthPhase = 'checking' | 'locked' | 'authenticating' | 'authenticated' | 'error'

export interface AuthStatusResponse {
  authenticated: boolean
  auth_method: AuthMethod | null
}

export interface AuthSessionResponse {
  authenticated: boolean
  expires_in: number
}

export interface AuthLogoutResponse {
  authenticated: boolean
  revoked: boolean
  scope: string
}

export interface AuthRotateResponse {
  rotated: boolean
  new_token: string
  sessions_revoked: boolean
}
