export interface ChatSettingsPanelProps {
  temperature: number
  setTemperature: (temp: number) => void
  maxTokens: number
  setMaxTokens: (tokens: number) => void
  systemPrompt: string
  setSystemPrompt: (prompt: string) => void
  sending: boolean
}

export function ChatSettingsPanel({
  temperature,
  setTemperature,
  maxTokens,
  setMaxTokens,
  systemPrompt,
  setSystemPrompt,
  sending,
}: ChatSettingsPanelProps) {
  return (
    <section
      className="chat-settings-panel"
      id="chat-settings-panel"
      aria-label="Chat generation settings"
    >
      <div className="chat-setting">
        <label htmlFor="chat-temperature">
          Temperature: {temperature.toFixed(1)}
        </label>
        <input
          id="chat-temperature"
          type="range"
          min="0"
          max="2"
          step="0.1"
          value={temperature}
          onChange={(event) => setTemperature(Number(event.target.value))}
          disabled={sending}
        />
        <p>
          Lower values are generally more predictable; higher values allow
          more variation.
        </p>
      </div>

      <div className="chat-setting">
        <label htmlFor="chat-max-tokens">
          Maximum response length (tokens)
        </label>
        <input
          id="chat-max-tokens"
          type="number"
          min="1"
          max="8192"
          step="1"
          value={maxTokens}
          onChange={(event) => {
            const value = Number(event.target.value)
            if (Number.isInteger(value) && value >= 1 && value <= 8192) {
              setMaxTokens(value)
            }
          }}
          disabled={sending}
        />
      </div>

      <div className="chat-setting">
        <label htmlFor="chat-system-prompt">
          System instructions (optional)
        </label>
        <textarea
          id="chat-system-prompt"
          value={systemPrompt}
          onChange={(event) => setSystemPrompt(event.target.value)}
          maxLength={5000}
          rows={3}
          placeholder="Example: Act as a helpful Python programming assistant."
          disabled={sending}
        />
      </div>

      <button
        type="button"
        className="secondary-button"
        onClick={() => {
          setTemperature(0.7)
          setMaxTokens(512)
          setSystemPrompt('')
        }}
        disabled={sending}
      >
        Reset settings
      </button>
    </section>
  )
}
