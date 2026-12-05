import type { RuntimeCapabilities, RuntimeStatus } from '../types'

export const DEFAULT_RUNTIME_CAPABILITIES: RuntimeCapabilities = {
  supports_chat: false,
  supports_chat_stream: false,
  can_list_models: false,
  can_pull_models: false,
  can_delete_models: false,
  has_byte_progress: false,
}

export const DEFAULT_OLLAMA_CAPABILITIES: RuntimeCapabilities = {
  supports_chat: true,
  supports_chat_stream: true,
  can_list_models: true,
  can_pull_models: true,
  can_delete_models: true,
  has_byte_progress: true,
}

export const DEFAULT_RUNTIME_STATUS: RuntimeStatus = {
  runtime: 'ollama',
  status: 'connected',
  model_count: 0,
  capabilities: DEFAULT_OLLAMA_CAPABILITIES,
}

export function formatRuntimeName(runtime?: string | null): string {
  if (!runtime) return 'Runtime'
  const trimmed = runtime.trim()
  if (!trimmed) return 'Runtime'

  const normalized = trimmed.toLowerCase()
  if (normalized === 'openai_compatible' || normalized === 'openai-compatible') {
    return 'OpenAI-Compatible'
  }
  if (normalized === 'ollama') {
    return 'Ollama'
  }

  return trimmed.charAt(0).toUpperCase() + trimmed.slice(1).toLowerCase()
}
