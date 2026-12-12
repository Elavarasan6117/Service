import { useState } from 'react'

import { api } from '../api/client'
import { messageOf } from '../lib/format'
import { MAPPING_LABELS, type ConnectionStatus, type TestResult } from '../types/contacts'

interface Props {
  status: ConnectionStatus
  onSaved: (status: ConnectionStatus) => void
}

// Connect or replace the shared Excel sheet link. Test first, then save.
// Only the admin can reach this. The link is never shown back once saved.
export function SheetConnection({ status, onSaved }: Props) {
  const [linkUrl, setLinkUrl] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  // The link that passed Test Connection. Saving is allowed only for this exact link.
  const [tested, setTested] = useState<{ url: string; result: TestResult } | null>(null)
  const [sheet, setSheet] = useState<string | undefined>(undefined)
  const [overrides, setOverrides] = useState<Record<string, string>>({})

  const cleanUrl = linkUrl.trim()
  const testPassed = tested !== null && tested.url === cleanUrl
  const result = testPassed ? tested.result : null

  async function runTest(nextSheet?: string, nextOverrides?: Record<string, string>) {
    if (!cleanUrl) {
      setError('Paste a shared spreadsheet link first.')
      return
    }
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const data = await api.connectionTest(cleanUrl, nextSheet, nextOverrides)
      setTested({ url: cleanUrl, result: data })
      setSheet(data.sheetName)
    } catch (err) {
      setTested(null)
      setError(messageOf(err))
    } finally {
      setBusy(false)
    }
  }

  function changeLink(value: string) {
    setLinkUrl(value)
    setTested(null)
    setSheet(undefined)
    setOverrides({})
    setError(null)
    setNotice(null)
  }

  function changeSheet(name: string) {
    setSheet(name)
    setOverrides({})
    void runTest(name, {})
  }

  function changeColumn(field: string, value: string) {
    const next = { ...overrides }
    if (value) next[field] = value
    else delete next[field]
    setOverrides(next)
    void runTest(sheet, next)
  }

  async function save() {
    if (!tested || !testPassed) return
    setBusy(true)
    setError(null)
    try {
      const saved = await api.connectionSave(cleanUrl, sheet, overrides)
      onSaved(saved)
      setNotice('Connected. Searches now read this sheet directly.')
      setLinkUrl('')
      setTested(null)
      setOverrides({})
    } catch (err) {
      setError(messageOf(err))
    } finally {
      setBusy(false)
    }
  }

  return (
    <section className="stack sheet-connection">
      <strong>{status.connected ? 'Replace the Excel sheet link' : 'Connect Excel sheet link'}</strong>
      <div className="field" style={{ maxWidth: 620 }}>
        <label htmlFor="directory-link">Shared spreadsheet link</label>
        <div className="row">
          <input
            id="directory-link"
            type="url"
            placeholder="https://docs.google.com/spreadsheets/d/…  or OneDrive / SharePoint link"
            value={linkUrl}
            disabled={busy}
            onChange={(e) => changeLink(e.target.value)}
            style={{ flex: 1 }}
          />
          <button type="button" className="btn" disabled={busy || cleanUrl === ''} onClick={() => void runTest()}>
            {busy ? 'Testing…' : 'Test Connection'}
          </button>
        </div>
        <span className="muted">
          Google Sheets, OneDrive or SharePoint. The file must be shared as “Anyone with the link”.
        </span>
      </div>

      {error && <div className="alert alert--error">{error}</div>}
      {notice && <div className="alert alert--ok">{notice}</div>}

      {result && (
        <div className="stack">
          <div className="alert alert--ok">
            <div className="alert__body">
              Connection OK. Found {result.totals.customers} customers in {result.sheetName}
              {result.totals.skipped > 0 && ` (${result.totals.skipped} rows without a name are not searchable)`}.
            </div>
          </div>

          {result.sheets.length > 1 && (
            <div className="field" style={{ maxWidth: 320 }}>
              <label htmlFor="directory-sheet">Sheet</label>
              <select id="directory-sheet" value={sheet ?? ''} disabled={busy} onChange={(e) => changeSheet(e.target.value)}>
                {result.sheets.map((s) => (
                  <option key={s.name} value={s.name}>
                    {s.name} ({s.rows} rows)
                  </option>
                ))}
              </select>
            </div>
          )}

          <div>
            <strong>Columns</strong>
            <p className="muted" style={{ margin: '4px 0 8px' }}>
              Detected automatically. Change one only if it was matched wrongly.
            </p>
            <div className="field-row">
              {Object.entries(MAPPING_LABELS).map(([field, label]) => (
                <div className="field" key={field}>
                  <label htmlFor={`map-${field}`}>{label}</label>
                  <select
                    id={`map-${field}`}
                    value={result.mapping[field] ?? ''}
                    disabled={busy}
                    onChange={(e) => changeColumn(field, e.target.value)}
                  >
                    <option value="">— not in this file —</option>
                    {result.headers.map((h) => (
                      <option key={h} value={h}>
                        {h}
                      </option>
                    ))}
                  </select>
                </div>
              ))}
            </div>
          </div>

          <div className="row">
            <button type="button" className="btn" disabled={busy} onClick={() => void save()}>
              {busy ? 'Saving…' : status.connected ? 'Save new link' : 'Save connection'}
            </button>
            <span className="muted">Saved only after the test passes. The old link stays until then.</span>
          </div>
        </div>
      )}
    </section>
  )
}
