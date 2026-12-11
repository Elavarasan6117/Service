import { useEffect, useState } from 'react'

import { api, ApiError } from '../api/client'
import {
  CONTACT_FIELD_LABELS,
  CONTACT_IMPORT_MODES,
  type ContactImportMode,
  type ContactRecord,
  type ContactsBasicResult,
  type ContactsBatch,
  type ContactsCommitResult,
  type ContactsPreview,
} from '../types/contacts'

interface Props {
  canManage: boolean
  canSearchBasic: boolean
}

function messageOf(error: unknown): string {
  if (error instanceof ApiError) return error.message
  // The browser reports a failed request (no response at all) as a TypeError.
  if (error instanceof TypeError) {
    return 'Could not reach the server. Check your connection, or ask the administrator to confirm the backend is updated, then try again.'
  }
  if (error instanceof Error) return error.message
  return 'Something went wrong. Please try again.'
}

export function ContactsPage({ canManage, canSearchBasic }: Props) {
  // Admins get the management tabs; viewers only get the basic search.
  const [tab, setTab] = useState<'import' | 'customers' | 'history' | 'search'>(
    canManage ? 'import' : 'search',
  )

  if (!canManage && !canSearchBasic) {
    return (
      <main className="layout">
        <div className="alert alert--error">You do not have access to customer contacts.</div>
      </main>
    )
  }

  const tabs = canManage
    ? [
        { key: 'import', label: 'Import Excel' },
        { key: 'customers', label: 'Customers' },
        { key: 'history', label: 'Import history' },
      ]
    : [{ key: 'search', label: 'Customer search' }]

  return (
    <main className="layout">
      <div className="card" style={{ gridColumn: '1 / -1' }}>
        <div className="card__header row">
          <strong>Customer Contacts</strong>
          <div className="grow" />
          <div className="row">
            {tabs.map((t) => (
              <button
                key={t.key}
                type="button"
                className={`btn ${tab === t.key ? '' : 'btn--secondary'} btn--sm`}
                onClick={() => setTab(t.key as typeof tab)}
              >
                {t.label}
              </button>
            ))}
          </div>
        </div>
        <div className="card__body">
          {tab === 'import' && canManage && <ImportPanel />}
          {tab === 'customers' && canManage && <CustomersPanel />}
          {tab === 'history' && canManage && <HistoryPanel />}
          {tab === 'search' && <SearchPanel />}
        </div>
      </div>
    </main>
  )
}

// --- Admin: import ---------------------------------------------------------

type ImportSource = { kind: 'file'; file: File } | { kind: 'link'; url: string }

function ImportPanel() {
  const [source, setSource] = useState<ImportSource | null>(null)
  const [linkUrl, setLinkUrl] = useState('')
  const [sheet, setSheet] = useState<string | undefined>(undefined)
  const [mapping, setMapping] = useState<Record<string, string> | undefined>(undefined)
  const [preview, setPreview] = useState<ContactsPreview | null>(null)
  const [mode, setMode] = useState<ContactImportMode>('ADD_NEW')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [result, setResult] = useState<ContactsCommitResult | null>(null)

  async function runPreview(next: ImportSource, nextSheet?: string, nextMapping?: Record<string, string>) {
    setBusy(true)
    setError(null)
    setResult(null)
    try {
      const data =
        next.kind === 'file'
          ? await api.contactsPreview(next.file, nextSheet, nextMapping)
          : await api.contactsLinkPreview(next.url, nextSheet, nextMapping)
      setPreview(data)
      setSheet(data.sheetName)
      setMapping(data.mapping)
    } catch (err) {
      setPreview(null)
      setError(messageOf(err))
    } finally {
      setBusy(false)
    }
  }

  function startSource(next: ImportSource) {
    setSource(next)
    setPreview(null)
    setResult(null)
    setError(null)
    setSheet(undefined)
    setMapping(undefined)
    void runPreview(next)
  }

  function onPick(picked: File | null) {
    if (picked) {
      startSource({ kind: 'file', file: picked })
    } else {
      setSource(null)
      setPreview(null)
      setError(null)
    }
  }

  function onCheckLink() {
    const url = linkUrl.trim()
    if (!url) {
      setError('Paste a shared link first.')
      return
    }
    startSource({ kind: 'link', url })
  }

  async function onConfirm() {
    if (!source || !preview) return
    setBusy(true)
    setError(null)
    try {
      const committed =
        source.kind === 'file'
          ? await api.contactsCommit(source.file, mode, sheet, mapping)
          : await api.contactsLinkCommit(source.url, mode, sheet, mapping)
      setResult(committed)
      setPreview(null)
      setSource(null)
    } catch (err) {
      setError(messageOf(err))
    } finally {
      setBusy(false)
    }
  }

  const headers = preview?.headers ?? []

  return (
    <div className="stack">
      <p className="muted" style={{ margin: 0 }}>
        Upload an Excel (.xlsx) or CSV file of customers, or paste a shared link to one. Nothing
        is saved until you confirm. Old .xls files must be saved as .xlsx first.
      </p>

      <div className="field" style={{ maxWidth: 420 }}>
        <label htmlFor="contacts-file">Spreadsheet</label>
        <input
          id="contacts-file"
          type="file"
          accept=".xlsx,.csv"
          disabled={busy}
          onChange={(e) => onPick(e.target.files?.[0] ?? null)}
        />
      </div>

      <div className="field" style={{ maxWidth: 560 }}>
        <label htmlFor="contacts-link">Or paste a shared link</label>
        <div className="row">
          <input
            id="contacts-link"
            type="url"
            placeholder="https://docs.google.com/spreadsheets/d/…"
            value={linkUrl}
            disabled={busy}
            onChange={(e) => setLinkUrl(e.target.value)}
            style={{ flex: 1 }}
          />
          <button
            type="button"
            className="btn"
            disabled={busy || linkUrl.trim() === ''}
            onClick={onCheckLink}
          >
            Check link
          </button>
        </div>
        <span className="muted">
          Google Sheets, OneDrive or SharePoint. The file must be shared as “Anyone with the link”.
        </span>
      </div>

      {busy && <p className="muted">Checking the file…</p>}
      {error && <div className="alert alert--error">{error}</div>}

      {result && (
        <div className="alert alert--ok">
          <div className="alert__body">
            Import complete from <strong>{result.fileName}</strong>: {result.inserted} added,{' '}
            {result.updated} updated, {result.skippedDuplicates} duplicates skipped,{' '}
            {result.skippedNew} new skipped, {result.rejected} rejected.
          </div>
        </div>
      )}

      {preview && (
        <div className="stack">
          {preview.sheets.length > 1 && (
            <div className="field" style={{ maxWidth: 320 }}>
              <label htmlFor="contacts-sheet">Sheet</label>
              <select
                id="contacts-sheet"
                value={sheet ?? ''}
                disabled={busy}
                onChange={(e) => source && void runPreview(source, e.target.value, undefined)}
              >
                {preview.sheets.map((s) => (
                  <option key={s.name} value={s.name}>
                    {s.name} ({s.rows} rows)
                  </option>
                ))}
              </select>
            </div>
          )}

          <div>
            <strong>Column mapping</strong>
            <p className="muted" style={{ margin: '4px 0 8px' }}>
              Detected automatically. Change a field if a column was matched wrongly.
            </p>
            <div className="field-row">
              {Object.entries(CONTACT_FIELD_LABELS).map(([field, label]) => (
                <div className="field" key={field}>
                  <label htmlFor={`map-${field}`}>{label}</label>
                  <select
                    id={`map-${field}`}
                    value={mapping?.[field] ?? ''}
                    disabled={busy}
                    onChange={(e) => {
                      const next = { ...(mapping ?? {}) }
                      if (e.target.value) next[field] = e.target.value
                      else delete next[field]
                      setMapping(next)
                      if (source) void runPreview(source, sheet, next)
                    }}
                  >
                    <option value="">— not in this file —</option>
                    {headers.map((h) => (
                      <option key={h} value={h}>
                        {h}
                      </option>
                    ))}
                  </select>
                </div>
              ))}
            </div>
          </div>

          <div className="metrics">
            <Metric label="Records" value={preview.totals.records} />
            <Metric label="Valid" value={preview.totals.valid} />
            <Metric label="New" value={preview.totals.newRecords} />
            <Metric label="Already in database" value={preview.totals.existingMatches} />
            <Metric label="Duplicates in file" value={preview.totals.duplicatesInFile} />
            <Metric label="Rejected" value={preview.totals.rejected} />
          </div>

          {preview.sampleRejected.length > 0 && (
            <IssueTable title="Rejected rows" rows={preview.sampleRejected} />
          )}
          {preview.sampleDuplicates.length > 0 && (
            <IssueTable title="Duplicate rows" rows={preview.sampleDuplicates} />
          )}

          <div>
            <strong>Preview of valid rows</strong>
            <div className="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Line</th>
                    <th>Name</th>
                    <th>Company</th>
                    <th>Phone</th>
                    <th>Email</th>
                  </tr>
                </thead>
                <tbody>
                  {preview.sampleValid.map((row) => (
                    <tr key={row.line}>
                      <td className="num">{row.line}</td>
                      <td>{row.name}</td>
                      <td>{row.company ?? '—'}</td>
                      <td className="code">{row.phone ?? '—'}</td>
                      <td>{row.email ?? '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          <fieldset className="stack" style={{ border: 'none', padding: 0, margin: 0 }}>
            <legend>
              <strong>When a customer already exists</strong>
            </legend>
            {CONTACT_IMPORT_MODES.map((option) => (
              <label key={option.value} className="row" style={{ alignItems: 'flex-start' }}>
                <input
                  type="radio"
                  name="import-mode"
                  value={option.value}
                  checked={mode === option.value}
                  onChange={() => setMode(option.value)}
                />
                <span>
                  <strong>{option.label}</strong>
                  <br />
                  <span className="muted">{option.help}</span>
                </span>
              </label>
            ))}
          </fieldset>

          <div className="row">
            <button
              type="button"
              className="btn"
              disabled={busy || preview.totals.valid === 0}
              onClick={() => void onConfirm()}
            >
              {busy ? 'Importing…' : `Import ${preview.totals.valid} valid rows`}
            </button>
            <span className="muted">Existing information is never deleted.</span>
          </div>
        </div>
      )}
    </div>
  )
}

function Metric({ label, value }: { label: string; value: number }) {
  return (
    <div className="metric">
      <div className="metric__value">{value}</div>
      <div className="metric__label">{label}</div>
    </div>
  )
}

function IssueTable({ title, rows }: { title: string; rows: { line: number; reason: string }[] }) {
  return (
    <div>
      <strong>{title}</strong>
      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Line</th>
              <th>Reason</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <tr key={`${title}-${row.line}-${row.reason}`}>
                <td className="num">{row.line}</td>
                <td>{row.reason}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

// --- Admin: customers ----------------------------------------------------

function CustomersPanel() {
  const [q, setQ] = useState('')
  const [page, setPage] = useState(1)
  const size = 25
  const [items, setItems] = useState<ContactRecord[]>([])
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [selected, setSelected] = useState<ContactRecord | null>(null)

  useEffect(() => {
    let cancelled = false
    const timer = window.setTimeout(() => {
      setLoading(true)
      setError(null)
      api
        .contactsSearch({ q: q.trim() || undefined, page, size })
        .then((data) => {
          if (cancelled) return
          setItems(data.items)
          setTotal(data.total)
        })
        .catch((err: unknown) => {
          if (!cancelled) setError(messageOf(err))
        })
        .finally(() => {
          if (!cancelled) setLoading(false)
        })
    }, 250)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [q, page])

  const pages = Math.max(1, Math.ceil(total / size))

  return (
    <div className="stack">
      <div className="field" style={{ maxWidth: 420 }}>
        <label htmlFor="contacts-q">Search by name, company, phone, email or customer ID</label>
        <input
          id="contacts-q"
          className="input"
          value={q}
          onChange={(e) => {
            setQ(e.target.value)
            setPage(1)
          }}
          placeholder="Start typing…"
        />
      </div>

      {error && <div className="alert alert--error">{error}</div>}
      <p className="muted" style={{ margin: 0 }}>
        {loading ? 'Searching…' : `${total} customer${total === 1 ? '' : 's'}`}
      </p>

      <div className="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Customer ID</th>
              <th>Name</th>
              <th>Company</th>
              <th>Phone</th>
              <th>Email</th>
            </tr>
          </thead>
          <tbody>
            {items.map((c) => (
              <tr
                key={c.id}
                onClick={() => setSelected(c)}
                style={{ cursor: 'pointer' }}
                aria-selected={selected?.id === c.id}
              >
                <td className="code">{c.customerRef}</td>
                <td>{c.name}</td>
                <td>{c.company ?? '—'}</td>
                <td className="code">{c.phone ?? '—'}</td>
                <td>{c.email ?? '—'}</td>
              </tr>
            ))}
            {!loading && items.length === 0 && (
              <tr>
                <td colSpan={5} className="muted">
                  No customers match this search.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      <div className="row">
        <button type="button" className="btn btn--secondary btn--sm" disabled={page <= 1} onClick={() => setPage(page - 1)}>
          Previous
        </button>
        <span className="muted">
          Page {page} of {pages}
        </span>
        <button
          type="button"
          className="btn btn--secondary btn--sm"
          disabled={page >= pages}
          onClick={() => setPage(page + 1)}
        >
          Next
        </button>
      </div>

      {selected && <CustomerDetail record={selected} onClose={() => setSelected(null)} />}
    </div>
  )
}

function CustomerDetail({ record, onClose }: { record: ContactRecord; onClose: () => void }) {
  const fields: [string, string | null][] = [
    ['Customer ID', record.customerRef],
    ['Name', record.name],
    ['Company', record.company],
    ['Contact person', record.contactPerson],
    ['Phone', record.phone],
    ['Email', record.email],
    ['GST', record.gst],
    ['Address', record.address],
  ]
  const extra = Object.entries(record.extra ?? {}).filter(([, v]) => v !== '')

  return (
    <div className="card">
      <div className="card__header row">
        <strong>{record.name}</strong>
        <div className="grow" />
        <button type="button" className="btn btn--secondary btn--sm" onClick={onClose}>
          Close
        </button>
      </div>
      <div className="card__body">
        <dl className="result-grid">
          {fields.map(([label, value]) => (
            <div key={label}>
              <dt className="muted">{label}</dt>
              <dd style={{ margin: 0 }}>{value ?? '—'}</dd>
            </div>
          ))}
        </dl>
        {extra.length > 0 && (
          <>
            <p className="muted" style={{ margin: '12px 0 6px' }}>
              Other spreadsheet columns
            </p>
            <dl className="result-grid">
              {extra.map(([label, value]) => (
                <div key={label}>
                  <dt className="muted">{label}</dt>
                  <dd style={{ margin: 0 }}>{value}</dd>
                </div>
              ))}
            </dl>
          </>
        )}
      </div>
    </div>
  )
}

// --- Admin: history ------------------------------------------------------

function HistoryPanel() {
  const [batches, setBatches] = useState<ContactsBatch[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [syncing, setSyncing] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  useEffect(() => {
    api
      .contactsHistory()
      .then(setBatches)
      .catch((err: unknown) => setError(messageOf(err)))
  }, [])

  async function onSync(batch: ContactsBatch) {
    setSyncing(batch.id)
    setNotice(null)
    setError(null)
    try {
      const r = await api.contactsResync(batch.id)
      setNotice(
        `${batch.fileName} synced: ${r.inserted} added, ${r.updated} updated, ${r.skippedDuplicates} duplicates skipped, ${r.rejected} rejected.`,
      )
      setBatches(await api.contactsHistory())
    } catch (err) {
      setError(messageOf(err))
    } finally {
      setSyncing(null)
    }
  }

  if (error) return <div className="alert alert--error">{error}</div>
  if (!batches) return <p className="muted">Loading…</p>
  if (batches.length === 0) return <p className="muted">No imports yet.</p>

  return (
    <>
      {notice && <div className="alert alert--ok">{notice}</div>}
      <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>When</th>
            <th>File</th>
            <th>Mode</th>
            <th className="num">Records</th>
            <th className="num">Added</th>
            <th className="num">Updated</th>
            <th className="num">Duplicates</th>
            <th className="num">Rejected</th>
            <th>By</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {batches.map((b) => (
            <tr key={b.id}>
              <td>{b.createdAt ? new Date(b.createdAt).toLocaleString() : '—'}</td>
              <td>
                {b.fileName}
                <div className="subtle">{b.sheetName}</div>
              </td>
              <td>{CONTACT_IMPORT_MODES.find((m) => m.value === b.mode)?.label ?? b.mode}</td>
              <td className="num">{b.totalRecords}</td>
              <td className="num">{b.inserted}</td>
              <td className="num">{b.updated}</td>
              <td className="num">{b.skippedDuplicates}</td>
              <td className="num">{b.rejected}</td>
              <td>{b.createdBy}</td>
              <td>
                {b.canResync && (
                  <button
                    type="button"
                    className="btn btn--secondary btn--sm"
                    disabled={syncing !== null}
                    onClick={() => void onSync(b)}
                  >
                    {syncing === b.id ? 'Syncing…' : 'Sync now'}
                  </button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      </div>
    </>
  )
}

// --- Viewer (and shared): basic search -----------------------------------

function SearchPanel() {
  const [q, setQ] = useState('')
  const [result, setResult] = useState<ContactsBasicResult | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [loading, setLoading] = useState(false)

  useEffect(() => {
    const term = q.trim()
    if (term.length < 2) {
      setResult(null)
      setError(null)
      return
    }
    let cancelled = false
    const timer = window.setTimeout(() => {
      setLoading(true)
      setError(null)
      api
        .contactsBasicSearch(term)
        .then((data) => {
          if (!cancelled) setResult(data)
        })
        .catch((err: unknown) => {
          if (!cancelled) setError(messageOf(err))
        })
        .finally(() => {
          if (!cancelled) setLoading(false)
        })
    }, 300)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [q])

  return (
    <div className="stack">
      <div className="field" style={{ maxWidth: 520 }}>
        <label htmlFor="contact-search">Customer or company name</label>
        <input
          id="contact-search"
          className="input"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="Type at least 2 letters…"
          autoComplete="off"
        />
      </div>

      {error && <div className="alert alert--error">{error}</div>}
      {loading && <p className="muted">Searching…</p>}

      {result && !loading && (
        <div className="stack">
          <div className={`status ${result.found ? 'status--available' : 'status--neutral'}`}>
            {result.found ? 'Customer Found' : 'Customer Not Found'}
          </div>
          {result.matches.length > 0 && (
            <ul className="stack" style={{ listStyle: 'none', margin: 0, padding: 0 }}>
              {result.matches.map((m, i) => (
                <li key={`${m.name}-${i}`}>
                  <strong>{m.name}</strong>
                  {m.company && <span className="muted"> · {m.company}</span>}
                  {m.customerRef && <span className="code muted"> · {m.customerRef}</span>}
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  )
}
