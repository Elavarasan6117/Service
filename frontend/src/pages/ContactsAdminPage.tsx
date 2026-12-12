import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'

import { api } from '../api/client'
import { SheetConnection } from '../components/SheetConnection'
import { formatDateTime, messageOf } from '../lib/format'
import type { ConnectionStatus } from '../types/contacts'

// Directory settings. Only the spreadsheet link and the column choices are saved.
// The sheet is read again on every search, and nothing read from it is kept.
export function ContactsAdminPage() {
  const [status, setStatus] = useState<ConnectionStatus | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)

  useEffect(() => {
    api
      .connectionStatus()
      .then(setStatus)
      .catch((err: unknown) => setLoadError(messageOf(err)))
  }, [])

  if (loadError) return <main className="layout"><div className="alert alert--error">{loadError}</div></main>
  if (!status) return <main className="layout"><p className="muted">Loading directory settings…</p></main>

  return (
    <main className="layout directory-admin">
      <div className="card" style={{ gridColumn: '1 / -1' }}>
        <div className="card__header row">
          <strong>Directory settings</strong>
          <div className="grow" />
          <Link className="btn btn--secondary btn--sm" to="/contacts">
            Back to search
          </Link>
        </div>

        <div className="card__body stack">
          <ConnectionSummary status={status} />
          <SheetConnection status={status} onSaved={setStatus} />
        </div>
      </div>
    </main>
  )
}

export function ConnectionSummary({ status }: { status: ConnectionStatus }) {
  return (
    <section className="stack">
      <div className="row">
        <span className={`status ${status.connected ? 'status--available' : 'status--neutral'}`}>
          {status.connected ? 'Connected' : 'Not connected'}
        </span>
      </div>

      <dl className="result-grid">
        <div>
          <dt className="muted">Source</dt>
          <dd style={{ margin: 0 }}>{status.sourceLabel ?? 'No Excel sheet connected'}</dd>
        </div>
        <div>
          <dt className="muted">Sheet</dt>
          <dd style={{ margin: 0 }}>{status.sheetName ?? '—'}</dd>
        </div>
        <div>
          <dt className="muted">Connected</dt>
          <dd style={{ margin: 0 }}>{status.connectedAt ? formatDateTime(status.connectedAt) : '—'}</dd>
        </div>
      </dl>

      <p className="muted" style={{ margin: 0 }}>
        The sheet is only read, never changed. It is read again on every search, so searches always use its
        latest contents. Nothing read from it is stored. Only the link and the column choices are saved.
      </p>
    </section>
  )
}
