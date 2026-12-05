export function WorkspacesView() {
  return (
    <section className="subpage">
      <div className="page-heading">
        <div>
          <span className="section-kicker">ORGANIZATION</span>
          <h2>Workspaces</h2>
          <p>Separate your projects, models, and AI sessions.</p>
        </div>
      </div>

      <article className="workspace-tile">
        <div className="workspace-tile-icon">⌂</div>
        <div>
          <h3>Personal workspace</h3>
          <p>Your default local environment</p>
        </div>
        <span className="workspace-current">CURRENT</span>
      </article>

      <div className="empty-state compact">
        <h3>More workspace controls are coming</h3>
        <p>
          Project-specific settings and persistent conversation history will be
          added in a later stage.
        </p>
      </div>
    </section>
  )
}
