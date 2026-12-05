import type { FormEvent } from 'react'
import { formatRuntimeName } from '../../utils/runtime'

export interface ChatInputAreaProps {
  message: string
  setMessage: (msg: string) => void
  selectedModel: string
  modelsLoading: boolean
  sending: boolean
  onSubmit: (event: FormEvent<HTMLFormElement>) => void | Promise<void>
  runtime?: string
  supportsChat?: boolean
  supportsChatStream?: boolean
}

export function ChatInputArea({
  message,
  setMessage,
  selectedModel,
  modelsLoading,
  sending,
  onSubmit,
  runtime = 'ollama',
  supportsChat = true,
  supportsChatStream = true,
}: ChatInputAreaProps) {
  const isInputDisabled =
    !selectedModel || modelsLoading || sending || !supportsChat || !supportsChatStream

  let composerNote: string
  if (!supportsChat) {
    composerNote = `Chat generation is not supported by ${formatRuntimeName(runtime)}.`
  } else if (!supportsChatStream) {
    composerNote = `Streaming chat is not supported by ${formatRuntimeName(runtime)}.`
  } else if (sending) {
    composerNote = 'Generating locally. Please wait…'
  } else if (selectedModel) {
    composerNote = `Using ${selectedModel} through your local ${formatRuntimeName(runtime)} runtime.`
  } else {
    composerNote = `Connect ${formatRuntimeName(runtime)} and install a model to start chatting.`
  }

  let placeholder = 'No model available'
  if (!supportsChat) {
    placeholder = `Chat is not supported by ${formatRuntimeName(runtime)}`
  } else if (!supportsChatStream) {
    placeholder = `Streaming is not supported by ${formatRuntimeName(runtime)}`
  } else if (selectedModel) {
    placeholder = `Message ${selectedModel}...`
  }

  return (
    <>
      <form
        className="chat-composer"
        onSubmit={(e) => {
          e.preventDefault()
          if (isInputDisabled || !message.trim()) return
          void onSubmit(e)
        }}
      >
        <input
          value={message}
          onChange={(event) => setMessage(event.target.value)}
          placeholder={placeholder}
          aria-label="Chat message"
          disabled={isInputDisabled}
        />
        <button
          type="submit"
          disabled={isInputDisabled || !message.trim()}
          aria-label="Send message"
        >
          →
        </button>
      </form>
      <p className="composer-note">{composerNote}</p>
    </>
  )
}
