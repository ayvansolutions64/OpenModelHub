import type { ChatMessage } from '../../types'
import { formatRuntimeName } from '../../utils/runtime'

export interface ChatMessageListProps {
  modelsLoading: boolean
  modelsError: string
  hasModels: boolean
  messagesLoading: boolean
  messages: ChatMessage[]
  selectedModel: string
  sending: boolean
  error: string
  onSelectSuggestion: (suggestion: string) => void
  onStop: () => void | Promise<void>
  onRetry: () => void | Promise<void>
  runtime?: string
  supportsChat?: boolean
}

export function ChatMessageList({
  modelsLoading,
  modelsError,
  hasModels,
  messagesLoading,
  messages,
  selectedModel,
  sending,
  error,
  onSelectSuggestion,
  onStop,
  onRetry,
  runtime = 'ollama',
  supportsChat = true,
}: ChatMessageListProps) {
  if (modelsLoading) {
    return (
      <div className="chat-welcome">
        <h3>Connecting to your model library…</h3>
        <p>Looking for models installed in {formatRuntimeName(runtime)}.</p>
      </div>
    )
  }

  if (modelsError) {
    return (
      <div className="chat-welcome" role="alert">
        <h3>Unable to load models</h3>
        <p>{modelsError}</p>
      </div>
    )
  }

  if (!hasModels) {
    return (
      <div className="chat-welcome">
        <h3>No installed models found</h3>
        <p>Install a supported model in {formatRuntimeName(runtime)} before starting a chat.</p>
      </div>
    )
  }

  if (!supportsChat && messages.length === 0) {
    return (
      <div className="chat-welcome" role="status">
        <h3>Chat generation unavailable</h3>
        <p>Chat generation is not supported by {formatRuntimeName(runtime)}.</p>
      </div>
    )
  }

  if (messagesLoading) {
    return (
      <div className="chat-welcome">
        <h3>Loading conversation…</h3>
        <p>Retrieving messages from storage.</p>
      </div>
    )
  }

  if (messages.length === 0) {
    return (
      <div className="chat-welcome">
        <div className="chat-emblem">
          <span />
          <span />
          <span />
        </div>
        <h3>What would you like to explore?</h3>
        <p>
          Your messages will be processed by the selected local model.
          Generation speed depends on your computer and the model.
        </p>
        <div className="suggestion-row">
          <button
            type="button"
            onClick={() => onSelectSuggestion('Explain how local AI models work.')}
          >
            Explain local AI
          </button>
          <button
            type="button"
            onClick={() => onSelectSuggestion('Help me write a Python script.')}
          >
            Write Python code
          </button>
        </div>
      </div>
    )
  }

  return (
    <>
      {!supportsChat && (
        <div className="chat-error capability-notice" role="status">
          Chat generation is not supported by {formatRuntimeName(runtime)}.
        </div>
      )}
      <div className="chat-messages" aria-live="polite">
        {messages.map((item, index) => (
          <article
            className={`chat-message chat-message-${item.role}`}
            key={`${index}-${item.role}`}
          >
            <span className="chat-message-role">
              {item.role === 'user'
                ? 'YOU'
                : item.role === 'assistant'
                  ? selectedModel
                  : 'SYSTEM'}
              {item.status === 'cancelled' && ' (cancelled)'}
              {item.status === 'error' && ' (interrupted)'}
            </span>
            <p>
              {item.content || (sending && index === messages.length - 1 ? '…' : '')}
            </p>
          </article>
        ))}
        {sending && (
          <div className="chat-thinking-row">
            <div className="chat-thinking" role="status">
              {selectedModel} is generating a response…
            </div>
            <button
              type="button"
              className="secondary-button stop-generation-button"
              onClick={() => void onStop()}
              aria-label="Stop generation"
            >
              ■ Stop generation
            </button>
          </div>
        )}
      </div>

      {error && (
        <div className="chat-error-banner" role="alert">
          <p className="chat-error">{error}</p>
          <button
            type="button"
            className="secondary-button retry-button"
            onClick={() => void onRetry()}
            disabled={sending}
          >
            Retry request
          </button>
        </div>
      )}
    </>
  )
}
