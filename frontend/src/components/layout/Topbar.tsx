import type { View } from '../../types'

type TopbarProps = {
  activeView: View
  onOpenSettings: () => void
}

export function Topbar({ activeView, onOpenSettings }: TopbarProps) {
  return (
    <header className="topbar">
      <div className="breadcrumb">
        <span>OpenModelHub</span>
        <span className="breadcrumb-divider">/</span>
        <strong>{activeView}</strong>
      </div>

      <div className="topbar-actions">
        <span className="local-badge">
          <span className="status-dot" />
          LOCAL-FIRST
        </span>
        <div className="topbar-divider" />
        <button
          className="icon-button"
          aria-label="Open settings"
          onClick={onOpenSettings}
        >
          ⚙
        </button>
      </div>
    </header>
  )
}
