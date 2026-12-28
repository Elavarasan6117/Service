import { useEffect, useRef, useState, type FormEvent } from 'react'
import { Link, useNavigate } from 'react-router-dom'

import { api, ApiError } from '../api/client'
import { SheetConnection } from '../components/SheetConnection'
import { coordinatesFromFields, validCoordinates } from '../lib/coordinates'
import { messageOf } from '../lib/format'
import type { ConnectionStatus, CustomerProfile, SearchItem, SearchResult } from '../types/contacts'

interface Props {
  canManage: boolean
}

const MIN_CHARS = 2

// Used only while the real status is unknown (for example, the database is down).
const UNKNOWN_STATUS: ConnectionStatus = {
  state: 'NOT_CONNECTED',
  connected: false,
  sourceLabel: null,
  sheetName: null,
  columnMapping: {},
  connectedAt: null,
  connectedBy: null,
}

// Search Existing Customer. Every search reads the connected Excel sheet on the
// server. The page shows one customer at a time and keeps nothing after Clear.
export function ContactsPage({ canManage }: Props) {
  const [query, setQuery] = useState('')
  const [searching, setSearching] = useState(false)
  const [result, setResult] = useState<SearchResult | null>(null)
  const [searchError, setSearchError] = useState<ApiError | string | null>(null)
  const [formError, setFormError] = useState<string | null>(null)

  const [loadingRecord, setLoadingRecord] = useState(false)
  const [profile, setProfile] = useState<CustomerProfile | null>(null)
  const [recordError, setRecordError] = useState<string | null>(null)

  const requestSeq = useRef(0)
  const navigate = useNavigate()

  // "View on Map" uses only the latitude and longitude read from the linked sheet.
  const sheetPoint = profile
    ? validCoordinates(profile.coordinates?.latitude, profile.coordinates?.longitude) ??
      coordinatesFromFields(profile.fields)
    : null
  const viewOnMap =
    sheetPoint && profile
      ? () =>
          navigate('/dashboard', {
            state: {
              focus: {
                name: profile.name,
                company: profile.company,
                customerRef: profile.customerRef,
                address: profile.fields.find((field) => /address/i.test(field.label))?.value || null,
                latitude: sheetPoint.latitude,
                longitude: sheetPoint.longitude,
              },
            },
          })
      : undefined
  const addOnMap =
    sheetPoint && profile && canManage
      ? () =>
          navigate('/dashboard', {
            state: {
              focus: {
                name: profile.name,
                company: profile.company,
                customerRef: profile.customerRef,
                address: profile.fields.find((field) => /address/i.test(field.label))?.value || null,
                latitude: sheetPoint.latitude,
                longitude: sheetPoint.longitude,
              },
              addLocation: true,
            },
          })
      : undefined

  // Admins can connect or change the sheet link from here, without leaving the page.
  const [connection, setConnection] = useState<ConnectionStatus | null>(null)
  const [statusError, setStatusError] = useState<string | null>(null)
  const [connectOpen, setConnectOpen] = useState(false)

  useEffect(() => {
    if (!canManage) return
    api
      .connectionStatus()
      .then((data) => {
        setConnection(data)
        setStatusError(null)
      })
      .catch((err: unknown) => {
        setConnection(null)
        setStatusError(messageOf(err))
      })
  }, [canManage])

  // With no sheet connected yet, or when the status cannot be loaded, the form is open straight away.
  // The form itself can still test a link while the database is unavailable.
  const showConnect = canManage && (connectOpen || connection === null || !connection.connected)

  async function loadRecord(item: SearchItem) {
    const seq = ++requestSeq.current
    setLoadingRecord(true)
    setRecordError(null)
    setProfile(null)
    try {
      const data = await api.directoryRecord(item)
      if (seq === requestSeq.current) setProfile(data)
    } catch (err) {
      if (seq === requestSeq.current) setRecordError(messageOf(err))
    } finally {
      if (seq === requestSeq.current) setLoadingRecord(false)
    }
  }

  async function onSearch(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const term = query.trim().replace(/\s+/g, ' ')
    if (term.length < MIN_CHARS) {
      setFormError(`Type at least ${MIN_CHARS} characters to search.`)
      return
    }
    const seq = ++requestSeq.current
    setFormError(null)
    setSearchError(null)
    setProfile(null)
    setRecordError(null)
    setResult(null)
    setSearching(true)
    try {
      const data = await api.directorySearch(term)
      if (seq !== requestSeq.current) return
      setResult(data)
      // A single match is the customer. Several matches wait for the user to choose.
      if (data.items.length === 1) {
        // loadRecord starts a newer request sequence, so clear the search spinner
        // before it invalidates this search's finally block.
        setSearching(false)
        void loadRecord(data.items[0])
      }
    } catch (err) {
      if (seq === requestSeq.current) {
        setSearchError(err instanceof ApiError ? err : messageOf(err))
      }
    } finally {
      if (seq === requestSeq.current) setSearching(false)
    }
  }

  function clearSearch() {
    requestSeq.current += 1
    setQuery('')
    setSearching(false)
    setResult(null)
    setSearchError(null)
    setFormError(null)
    setProfile(null)
    setRecordError(null)
    setLoadingRecord(false)
  }

  const busy = searching || loadingRecord
  const notFound = result !== null && !result.found

  return (
    <main className="layout directory">
      <div className="card directory__panel">
        <div className="card__header directory__header">
          <div>
            <strong className="directory__title">Search Existing Customer</strong>
            <div className="subtle">Read live from the connected Excel sheet</div>
          </div>
          <div className="grow" />
          {canManage && (
            <button type="button" className="btn btn--sm" onClick={() => setConnectOpen((open) => !open)}>
              {connectOpen ? 'Close sheet link' : connection?.connected ? 'Change sheet link' : 'Connect sheet link'}
            </button>
          )}
          {canManage && (
            <Link className="btn btn--secondary btn--sm" to="/contacts/admin">
              Directory settings
            </Link>
          )}
        </div>

        <div className="card__body stack">
          {canManage && statusError && (
            <div className="alert alert--error">
              Could not load the sheet connection status. {statusError}
            </div>
          )}

          {showConnect && (
            <div className="directory__connect">
              <SheetConnection
                status={connection ?? UNKNOWN_STATUS}
                onSaved={(saved) => {
                  setConnection(saved)
                  setStatusError(null)
                  setConnectOpen(false)
                }}
              />
            </div>
          )}

          <form className="directory__search" role="search" onSubmit={(e) => void onSearch(e)}>
            <label htmlFor="directory-search" className="directory__label">
              Client Name or Company Name
            </label>
            <div className="directory__input-row">
              <input
                id="directory-search"
                className="input directory__input"
                type="search"
                placeholder="Search by Client Name or Company Name..."
                autoComplete="off"
                spellCheck={false}
                value={query}
                onChange={(e) => setQuery(e.target.value)}
              />
              <button type="submit" className="btn" disabled={busy || query.trim() === ''}>
                {searching ? 'Searching…' : 'Search'}
              </button>
              {(query || result || profile) && (
                <button type="button" className="btn btn--secondary" onClick={clearSearch}>
                  Clear search
                </button>
              )}
            </div>
          </form>

          {formError && <div className="alert alert--error">{formError}</div>}

          {searching && (
            <div className="loading-line" role="status">
              <span className="spinner" aria-hidden="true" /> Reading the Excel sheet…
            </div>
          )}

          {searchError instanceof ApiError && searchError.code === 'EXCEL_CONNECTION_FAILED' && (
            <div className="alert alert--error">
              <div className="alert__body">
                <strong>Excel Connection Failed.</strong> {searchError.message} No customer details are
                shown. Try again later, or ask an administrator to test the connection.
              </div>
            </div>
          )}
          {searchError instanceof ApiError && searchError.code === 'EXCEL_NOT_CONNECTED' && (
            <div className="alert alert--info">
              No Excel sheet is connected yet. An administrator needs to connect one in Directory
              settings.
            </div>
          )}
          {typeof searchError === 'string' && <div className="alert alert--error">{searchError}</div>}

          {notFound && (
            <div className="alert alert--info">
              <strong>Customer Not Found</strong>
              <div>No customer in the Excel sheet matches “{query.trim()}”. Check the spelling, or try part of the name.</div>
            </div>
          )}

          {result && result.found && !profile && result.items.length > 1 && (
            <section className="stack">
              <p className="muted" style={{ margin: 0 }}>
                {result.total} customers match. Choose the correct one.
                {result.truncated && ` Only the first ${result.items.length} are listed. Type more of the name to narrow it.`}
              </p>
              <ul className="directory__results" aria-label="Matching customers">
                {result.items.map((item) => (
                  <li key={item.line}>
                    <button
                      type="button"
                      className="directory__result"
                      disabled={busy}
                      onClick={() => void loadRecord(item)}
                    >
                      <span className="directory__option-name">{item.name}</span>
                      {item.company && <span className="directory__option-company">{item.company}</span>}
                      {item.customerRef && <span className="code muted">{item.customerRef}</span>}
                    </button>
                  </li>
                ))}
              </ul>
            </section>
          )}

          {loadingRecord && (
            <div className="loading-line" role="status">
              <span className="spinner" aria-hidden="true" /> Loading customer details…
            </div>
          )}
          {recordError && <div className="alert alert--error">{recordError}</div>}
          {profile && !loadingRecord && (
            <CustomerDetails profile={profile} onViewOnMap={viewOnMap} onAddOnMap={addOnMap} />
          )}
        </div>
      </div>
    </main>
  )
}

function CustomerDetails({
  profile,
  onViewOnMap,
  onAddOnMap,
}: {
  profile: CustomerProfile
  onViewOnMap?: () => void
  onAddOnMap?: () => void
}) {
  return (
    <section className="profile" aria-labelledby="profile-title">
      <header className="profile__header">
        <div>
          <h2 id="profile-title" className="profile__name">
            {profile.name}
          </h2>
          <div className="muted">{profile.company ?? 'Not Available'}</div>
        </div>
        <div className="grow" />
        {profile.customerRef && <span className="profile__badge">Customer ID {profile.customerRef}</span>}
        {onViewOnMap && (
          <button type="button" className="btn btn--sm" onClick={onViewOnMap}>
            View on Map
          </button>
        )}
        {onAddOnMap && (
          <button type="button" className="btn btn--secondary btn--sm" onClick={onAddOnMap}>
            Add as location
          </button>
        )}
      </header>

      <dl className="profile__grid">
        {profile.fields.map((field) => (
          <div key={field.label} className="profile__field">
            <dt>{field.label}</dt>
            <dd>{field.value === '' ? <span className="muted">Not Available</span> : field.value}</dd>
          </div>
        ))}
      </dl>
    </section>
  )
}
