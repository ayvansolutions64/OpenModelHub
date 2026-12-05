import type { RuntimeStatus } from '../../types'
import { formatRuntimeName } from '../../utils/runtime'

type StatusbarProps = {
  runtimeStatus: RuntimeStatus
}

export function Statusbar({ runtimeStatus }: StatusbarProps) {
  const runtimeName = formatRuntimeName(runtimeStatus.runtime)
  return (
    <footer className="statusbar">
      <div>
        <span
          className={`status-dot ${runtimeStatus.status === 'connected' ? '' : 'offline'}`}
        />
        {runtimeStatus.status === 'connected'
          ? `Connected to ${runtimeName} · ${runtimeStatus.model_count} model${runtimeStatus.model_count === 1 ? '' : 's'} available`
          : `${runtimeName} disconnected · Start ${runtimeName} to connect`}
      </div>
      <span>OpenModelHub · Local AI workspace</span>
    </footer>
  )
}
