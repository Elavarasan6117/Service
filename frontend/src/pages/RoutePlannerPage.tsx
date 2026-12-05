import { useCallback, useEffect, useRef, useState } from 'react'

import { api } from '../api/client'
import { type InsertionContext, AddressSearch, CustomerSearch, RouteEditor } from '../components/RouteEditor'
import { type CandidatePoint, ROUTE_COLOURS, RoutePlannerMap } from '../components/RoutePlannerMap'
import type {
  ConnectionCheck,
  ConnectionPreview,
  ConnectionSuggestion,
  Customer,
  PlannedRoute,
  PlannedRouteListItem,
  PlannedRouteListPage,
  PlannedRouteSummary,
} from '../types/api'

interface Props {
  canWrite: boolean
  canDelete: boolean
  /** Admins only. Passed to the editor's customer pickers. */
  canDeleteCustomers?: boolean
}

type EditorState = { route: PlannedRoute | null; insertion?: InsertionContext | null } | null

function km(meters: number | null | undefined): string {
  return meters === null || meters === undefined ? '—' : `${(meters / 1000).toFixed(2)} km`
}

function minutes(seconds: number | null | undefined): string {
  return seconds === null || seconds === undefined ? '—' : `${Math.ceil(seconds / 60)} min`
}

function formatDate(value: string): string {
  return new Date(value).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' })
}

function errorText(exception: unknown): string {
  return (exception as Error).message || 'Something went wrong.'
}

export function RoutePlannerPage({ canWrite, canDelete, canDeleteCustomers = false }: Props) {
  const [summary, setSummary] = useState<PlannedRouteSummary | null>(null)
  const [list, setList] = useState<PlannedRouteListPage | null>(null)
  const [enabledRoutes, setEnabledRoutes] = useState<PlannedRoute[]>([])
  const [search, setSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState('')
  const [page, setPage] = useState(1)
  const [viewing, setViewing] = useState<PlannedRoute | null>(null)
  const [editor, setEditor] = useState<EditorState>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busyId, setBusyId] = useState<string | null>(null)

  // Connection check state
  const [checkCustomer, setCheckCustomer] = useState<Customer | null>(null)
  const [check, setCheck] = useState<ConnectionCheck | null>(null)
  const [checkBusy, setCheckBusy] = useState(false)
  const [ignored, setIgnored] = useState<Set<string>>(new Set())

  const refresh = useCallback(async () => {
    try {
      const [nextSummary, nextList, nextEnabled] = await Promise.all([
        api.routePlannerSummary(),
        api.listPlannerRoutes({
          q: search.trim() || undefined,
          status: statusFilter || undefined,
          page,
          page_size: 10,
        }),
        api.listEnabledPlannerRoutes(),
      ])
      setSummary(nextSummary)
      setList(nextList)
      setEnabledRoutes(nextEnabled)
      setError(null)
    } catch (exception) {
      setError(errorText(exception))
    }
  }, [search, statusFilter, page])

  const [contextPoints, setContextPoints] = useState<
    { latitude: number; longitude: number; label: string; kind: 'warehouse' | 'service' }[]
  >([])
  useEffect(() => {
    let active = true
    Promise.all([api.listWarehouses(), api.listServiceLocations({ status: 'ACTIVE', page_size: 1000 })])
      .then(([warehouses, locations]) => {
        if (!active) return
        setContextPoints([
          ...warehouses
            .filter((w) => w.status === 'ACTIVE')
            .map((w) => ({ latitude: w.latitude, longitude: w.longitude, label: w.warehouseName, kind: 'warehouse' as const })),
          ...locations.items
            .filter((l) => l.latitude !== null && l.longitude !== null)
            .map((l) => ({ latitude: l.latitude as number, longitude: l.longitude as number, label: l.locationName, kind: 'service' as const })),
        ])
      })
      .catch((exception: Error) => active && setError(`Could not load warehouses or service locations: ${exception.message}`))
    return () => {
      active = false
    }
  }, [])

  useEffect(() => {
    const timer = window.setTimeout(() => void refresh(), search ? 250 : 0)
    return () => window.clearTimeout(timer)
  }, [refresh, search])

  const run = async (id: string | null, action: () => Promise<unknown>, success?: string) => {
    setBusyId(id)
    setError(null)
    setNotice(null)
    try {
      await action()
      if (success) setNotice(success)
      await refresh()
    } catch (exception) {
      setError(errorText(exception))
    } finally {
      setBusyId(null)
    }
  }

  const openRoute = async (item: PlannedRouteListItem) => {
    try {
      setViewing(await api.getPlannerRoute(item.id))
    } catch (exception) {
      setError(errorText(exception))
    }
  }

  const openEditor = async (item: PlannedRouteListItem) => {
    try {
      setEditor({ route: await api.getPlannerRoute(item.id) })
    } catch (exception) {
      setError(errorText(exception))
    }
  }

  const toggleStatus = (item: PlannedRouteListItem) =>
    run(
      item.id,
      () => api.setPlannerRouteStatus(item.id, item.status !== 'ENABLED', item.version),
      item.status === 'ENABLED' ? `${item.routeName} disabled. It is kept but hidden from the map and suggestions.` : `${item.routeName} enabled.`,
    )

  const duplicate = (item: PlannedRouteListItem) =>
    run(item.id, () => api.duplicatePlannerRoute(item.id), `Created a disabled copy of ${item.routeName}.`)

  const remove = (item: PlannedRouteListItem) => {
    if (!window.confirm(`Delete route "${item.routeName}"? Its history is kept.`)) return
    void run(item.id, () => api.deletePlannerRoute(item.id), `${item.routeName} deleted.`)
    if (viewing?.id === item.id) setViewing(null)
  }

  const runConnectionCheck = async (customer: Customer) => {
    setCheckCustomer(customer)
    setCheck(null)
    setIgnored(new Set())
    setCheckBusy(true)
    try {
      setCheck(await api.connectionCheck({ customerId: customer.id }))
    } catch (exception) {
      setError(errorText(exception))
    } finally {
      setCheckBusy(false)
    }
  }

  const addToRoute = async (suggestion: ConnectionSuggestion) => {
    if (!checkCustomer) return
    const target = enabledRoutes.find((r) => r.id === suggestion.routeId)
    if (!target) {
      setError('That route changed. Refresh and check again.')
      return
    }
    try {
      const preview = await api.insertionPreview(
        target.id!,
        checkCustomer.id,
        suggestion.suggestedInsertPosition,
        target.version ?? 1,
      )
      setEditor({
        route: target,
        insertion: { customerId: checkCustomer.id, position: suggestion.suggestedInsertPosition, preview },
      })
    } catch (exception) {
      setError(errorText(exception))
    }
  }

  // ----- Preview a new customer on saved routes (preview only; nothing is saved) -----
  const PREVIEW_COLOURS = ['#db2777', '#d97706', '#0d9488', '#7c3aed']
  const [previewPoint, setPreviewPoint] = useState<{ latitude: number; longitude: number; label: string } | null>(null)
  const [preview, setPreview] = useState<ConnectionPreview | null>(null)
  const [previewBusy, setPreviewBusy] = useState(false)
  const [previewError, setPreviewError] = useState<string | null>(null)
  const [selectedPreviewId, setSelectedPreviewId] = useState<string | null>(null)
  const [pickOnMap, setPickOnMap] = useState(false)
  const [previewLat, setPreviewLat] = useState('')
  const [previewLng, setPreviewLng] = useState('')
  const previewCache = useRef(new Map<string, ConnectionPreview>())
  const previewSeq = useRef(0)

  // Calculate only after the user stops moving the point. Repeated points come from the cache,
  // and a response for an older point is ignored when a newer one has started.
  useEffect(() => {
    const seq = ++previewSeq.current
    if (!previewPoint) {
      setPreview(null)
      setSelectedPreviewId(null)
      setPreviewBusy(false)
      setPreviewError(null)
      return
    }
    const key = `${previewPoint.latitude.toFixed(5)},${previewPoint.longitude.toFixed(5)}`
    const cached = previewCache.current.get(key)
    if (cached) {
      setPreview(cached)
      setSelectedPreviewId(cached.previews[0]?.routeId ?? null)
      setPreviewBusy(false)
      setPreviewError(null)
      return
    }
    setPreview(null)
    setSelectedPreviewId(null)
    setPreviewBusy(false)
    setPreviewError(null)
    const timer = window.setTimeout(() => {
      setPreviewBusy(true)
      api
        .connectionPreview({ latitude: previewPoint.latitude, longitude: previewPoint.longitude })
        .then((result) => {
          if (seq !== previewSeq.current) return
          if (previewCache.current.size >= 30) {
            const oldest = previewCache.current.keys().next().value
            if (oldest !== undefined) previewCache.current.delete(oldest)
          }
          previewCache.current.set(key, result)
          setPreview(result)
          setSelectedPreviewId(result.previews[0]?.routeId ?? null)
        })
        .catch((exception) => {
          if (seq === previewSeq.current) setPreviewError(errorText(exception))
        })
        .finally(() => {
          if (seq === previewSeq.current) setPreviewBusy(false)
        })
    }, 600)
    return () => window.clearTimeout(timer)
  }, [previewPoint])

  const previewRoutes = (preview?.previews ?? []).map((item, index) => ({
    id: item.routeId,
    name: item.routeName,
    geometry: item.geometry,
    colour: PREVIEW_COLOURS[index % PREVIEW_COLOURS.length],
    selected: item.routeId === selectedPreviewId,
  }))
  const selectedPreview = preview?.previews.find((item) => item.routeId === selectedPreviewId) ?? null

  const candidate: CandidatePoint | null =
    checkCustomer && checkCustomer.latitude !== null && checkCustomer.longitude !== null
      ? { latitude: checkCustomer.latitude, longitude: checkCustomer.longitude, label: checkCustomer.customerName }
      : null

  const visibleSuggestions = (check?.suggestions ?? []).filter((s) => !ignored.has(s.routeId))
  const routeColour = (routeId: string) => {
    const index = enabledRoutes.findIndex((r) => r.id === routeId)
    return ROUTE_COLOURS[(index < 0 ? 0 : index) % ROUTE_COLOURS.length]
  }

  if (editor) {
    return (
      <div className="layout route-planner">
        <div className="column route-planner__full">
          <RouteEditor
            route={editor.route}
            insertion={editor.insertion ?? null}
            enabledRoutes={enabledRoutes}
            canDeleteCustomers={canDeleteCustomers}
            candidate={editor.insertion ? candidate : null}
            onClose={() => setEditor(null)}
            onSaved={(saved) => {
              setEditor(null)
              setViewing(saved)
              setNotice(`Saved ${saved.routeName} (version ${saved.version}).`)
              void refresh()
            }}
          />
        </div>
      </div>
    )
  }

  return (
    <div className="layout route-planner">
      <div className="column route-planner__full">
        <div className="route-planner__header">
          <div>
            <h1>Route Planner</h1>
            <p className="subtle">Plan customer routes on real roads. Enabled routes are used for new-customer suggestions.</p>
          </div>
          {canWrite && (
            <button type="button" className="btn" onClick={() => setEditor({ route: null })}>
              Create New Route
            </button>
          )}
        </div>

        {error && (
          <div className="alert alert--error" role="alert">
            <span aria-hidden="true">⚠</span>
            <div className="alert__body">{error}</div>
          </div>
        )}
        {notice && !error && (
          <div className="alert alert--ok" role="status">
            <span aria-hidden="true">✓</span>
            <div className="alert__body">{notice}</div>
          </div>
        )}

        <div className="metrics route-planner__metrics">
          <div className="metric"><div className="metric__label">Total routes</div><div className="metric__value">{summary?.totalRoutes ?? '—'}</div></div>
          <div className="metric metric--ok"><div className="metric__label">Enabled</div><div className="metric__value">{summary?.enabledRoutes ?? '—'}</div></div>
          <div className="metric"><div className="metric__label">Disabled</div><div className="metric__value">{summary?.disabledRoutes ?? '—'}</div></div>
          <div className="metric"><div className="metric__label">Customers on routes</div><div className="metric__value">{summary?.customersAssigned ?? '—'}</div></div>
          <div className="metric"><div className="metric__label">Total route distance</div><div className="metric__value">{summary ? `${summary.totalDistanceKm.toFixed(1)} km` : '—'}</div></div>
        </div>

        <div className="route-planner__grid">
          <div className="card">
            <div className="card__header">
              Routes
              <span className="subtle" style={{ textTransform: 'none' }}>{list ? `${list.total} total` : 'loading…'}</span>
            </div>
            <div className="card__body">
              <div className="route-planner__filters">
                <input
                  className="input"
                  type="search"
                  placeholder="Search by name, code or start/end"
                  aria-label="Search routes"
                  value={search}
                  onChange={(event) => {
                    setSearch(event.target.value)
                    setPage(1)
                  }}
                />
                <select
                  className="input"
                  aria-label="Filter by status"
                  value={statusFilter}
                  onChange={(event) => {
                    setStatusFilter(event.target.value)
                    setPage(1)
                  }}
                >
                  <option value="">All statuses</option>
                  <option value="ENABLED">Enabled</option>
                  <option value="DISABLED">Disabled</option>
                </select>
              </div>

              {list && list.items.length === 0 && (
                <p className="empty">No routes match. {canWrite ? 'Create a route to begin.' : ''}</p>
              )}

              {list && list.items.length > 0 && (
                <div className="table-wrap">
                  <table className="data">
                    <thead>
                      <tr>
                        <th>Route</th>
                        <th>Start → End</th>
                        <th>Stops</th>
                        <th>Distance</th>
                        <th>Duration</th>
                        <th>Status</th>
                        <th>Last updated</th>
                        <th aria-label="Actions" />
                      </tr>
                    </thead>
                    <tbody>
                      {list.items.map((item) => (
                        <tr key={item.id} className={viewing?.id === item.id ? 'route-planner__row--active' : undefined}>
                          <td>
                            <strong>{item.routeName}</strong>
                            <div className="subtle">{item.routeCode}</div>
                          </td>
                          <td>{item.startLabel} → {item.endLabel}</td>
                          <td className="num">{item.stopCount}</td>
                          <td className="num">{km(item.totalDistanceMeters)}</td>
                          <td className="num">{minutes(item.totalDurationSeconds)}</td>
                          <td>
                            <span className={`status ${item.status === 'ENABLED' ? 'status--available' : 'status--neutral'}`}>
                              {item.status === 'ENABLED' ? 'Enabled' : 'Disabled'}
                            </span>
                          </td>
                          <td>
                            {formatDate(item.updatedAt)}
                            <div className="subtle">by {item.updatedByLabel}</div>
                          </td>
                          <td className="route-planner__actions">
                            <button type="button" className="btn btn--secondary btn--sm" onClick={() => void openRoute(item)}>View</button>
                            {canWrite && (
                              <>
                                <button type="button" className="btn btn--secondary btn--sm" onClick={() => void openEditor(item)}>Edit</button>
                                <button type="button" className="btn btn--secondary btn--sm" disabled={busyId === item.id} onClick={() => void toggleStatus(item)}>
                                  {item.status === 'ENABLED' ? 'Disable' : 'Enable'}
                                </button>
                                <button type="button" className="btn btn--secondary btn--sm" disabled={busyId === item.id} onClick={() => void duplicate(item)}>Duplicate</button>
                              </>
                            )}
                            {canDelete && (
                              <button type="button" className="btn btn--danger btn--sm" disabled={busyId === item.id} onClick={() => remove(item)}>Delete</button>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}

              {list && list.total > list.pageSize && (
                <div className="route-planner__pager">
                  <button type="button" className="btn btn--secondary btn--sm" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>Previous</button>
                  <span className="subtle">Page {list.page} of {Math.ceil(list.total / list.pageSize)}</span>
                  <button type="button" className="btn btn--secondary btn--sm" disabled={page * list.pageSize >= list.total} onClick={() => setPage((p) => p + 1)}>Next</button>
                </div>
              )}

              {summary && summary.recentlyUpdated.length > 0 && (
                <p className="subtle route-planner__recent">
                  Recently updated: {summary.recentlyUpdated.map((r) => r.routeName).join(', ')}
                </p>
              )}
            </div>
          </div>

          <div className="route-planner__side">
            <div className="card">
              <div className="card__header">Map</div>
              <div className="card__body card__body--flush">
                <RoutePlannerMap
                  routes={enabledRoutes}
                  contextPoints={contextPoints}
                  previewPoint={previewPoint}
                  previewRoutes={previewRoutes}
                  onPreviewDragEnd={(latitude, longitude) => setPreviewPoint({ latitude, longitude, label: 'New customer' })}
                  clickMode={pickOnMap ? 'candidate' : 'off'}
                  onMapClick={(latitude, longitude) => {
                    if (!pickOnMap) return
                    setPreviewPoint({ latitude, longitude, label: 'New customer' })
                    setPickOnMap(false)
                  }}
                  highlightedRouteId={viewing?.id ?? null}
                  editing={null}
                  candidate={candidate}
                  height={380}
                />
              </div>
            </div>

            {viewing && (
              <div className="card">
                <div className="card__header">
                  {viewing.routeName}
                  <span className="subtle" style={{ textTransform: 'none' }}>
                    {viewing.routeCode} · {viewing.status === 'ENABLED' ? 'Enabled' : 'Disabled'} · version {viewing.version}
                  </span>
                </div>
                <div className="card__body">
                  <p className="subtle">{viewing.description}</p>
                  <p>
                    <strong>{km(viewing.totalDistanceMeters)}</strong> · {viewing.estimatedDurationMinutes} min · {viewing.stops.length} stops
                  </p>
                  <ol className="route-planner__stops">
                    <li><strong>Start:</strong> {viewing.start.label}</li>
                    {viewing.stops.map((stop) => (
                      <li key={stop.position}>{stop.position}. {stop.customerName} <span className="subtle">{stop.customerCode}</span></li>
                    ))}
                    <li><strong>End:</strong> {viewing.end.label}</li>
                  </ol>
                  {viewing.waypoints.length > 0 && (
                    <p className="subtle">{viewing.waypoints.length} manual road waypoint(s) saved.</p>
                  )}
                  <p className="subtle">Last changed by {viewing.updatedByLabel}{viewing.updatedAt ? ` on ${formatDate(viewing.updatedAt)}` : ''}.</p>
                </div>
              </div>
            )}

            {canWrite && (
              <div className="card">
                <div className="card__header">
                  Preview New Customer Route
                  <span className="subtle" style={{ textTransform: 'none' }}>Preview only. Nothing is saved.</span>
                </div>
                <div className="card__body">
                  <AddressSearch
                    onSelect={(label, latitude, longitude) => setPreviewPoint({ latitude, longitude, label })}
                  />
                  <div className="route-manual__coords" style={{ marginTop: 8 }}>
                    <input className="input" inputMode="decimal" placeholder="Latitude" aria-label="Preview latitude"
                      value={previewLat} onChange={(event) => setPreviewLat(event.target.value)} />
                    <input className="input" inputMode="decimal" placeholder="Longitude" aria-label="Preview longitude"
                      value={previewLng} onChange={(event) => setPreviewLng(event.target.value)} />
                  </div>
                  <div className="route-preview-actions">
                    <button
                      type="button"
                      className="btn btn--secondary btn--sm"
                      disabled={previewLat.trim() === '' || previewLng.trim() === '' || Number.isNaN(Number(previewLat)) || Number.isNaN(Number(previewLng))}
                      onClick={() => setPreviewPoint({ latitude: Number(previewLat), longitude: Number(previewLng), label: 'New customer' })}
                    >
                      Preview at coordinates
                    </button>
                    <button
                      type="button"
                      className={`btn btn--sm ${pickOnMap ? 'btn--danger' : 'btn--secondary'}`}
                      onClick={() => setPickOnMap((value) => !value)}
                    >
                      {pickOnMap ? 'Cancel map pick' : 'Click on map'}
                    </button>
                    <button
                      type="button"
                      className="btn btn--secondary btn--sm"
                      disabled={!previewPoint}
                      onClick={() => {
                        setPreviewPoint(null)
                        setPickOnMap(false)
                      }}
                    >
                      Clear Preview
                    </button>
                  </div>
                  <p className="subtle">You can also drag the pink N marker on the map.</p>

                  {previewBusy && <p className="subtle">Calculating road routes…</p>}
                  {previewError && (
                    <div className="alert alert--error" role="alert">
                      <span aria-hidden="true">⚠</span>
                      <div className="alert__body">{previewError}</div>
                    </div>
                  )}
                  {preview && !previewBusy && preview.previews.length === 0 && (
                    <p className="empty">{preview.message}</p>
                  )}
                  {preview && preview.previews.length > 0 && (
                    <>
                      <div className="route-preview-options">
                        {preview.previews.map((item, index) => (
                          <button
                            key={item.routeId}
                            type="button"
                            className={`btn btn--sm ${item.routeId === selectedPreviewId ? '' : 'btn--secondary'}`}
                            style={{ borderLeft: `4px solid ${PREVIEW_COLOURS[index % PREVIEW_COLOURS.length]}` }}
                            onClick={() => setSelectedPreviewId(item.routeId)}
                          >
                            {item.routeName}
                          </button>
                        ))}
                      </div>
                      {selectedPreview && (
                        <dl className="route-suggestion__facts">
                          <dt>Existing route</dt><dd>{selectedPreview.routeName}</dd>
                          <dt>Nearest existing customer</dt><dd>{selectedPreview.nearestStopLabel}</dd>
                          <dt>Road distance to connection</dt><dd>{km(selectedPreview.roadDistanceToStopMeters)}</dd>
                          <dt>Suggested insertion</dt>
                          <dd>Stop {selectedPreview.suggestedInsertPosition}, between {selectedPreview.insertAfterLabel} and {selectedPreview.insertBeforeLabel}</dd>
                          <dt>Existing route distance</dt><dd>{km(selectedPreview.existingDistanceMeters)} · {minutes(selectedPreview.existingDurationSeconds)}</dd>
                          <dt>Estimated additional distance</dt><dd>+{km(selectedPreview.additionalDistanceMeters)}</dd>
                          <dt>Proposed total distance</dt><dd>{km(selectedPreview.proposedDistanceMeters)} · {minutes(selectedPreview.proposedDurationSeconds)}</dd>
                          <dt>Estimated additional time</dt><dd>+{minutes(selectedPreview.additionalDurationSeconds)}</dd>
                          <dt>Stop order in proposal</dt><dd>{selectedPreview.stopOrder.join(' → ')}</dd>
                        </dl>
                      )}
                      {selectedPreview?.warnings.map((warning) => (
                        <p key={warning} className="subtle">{warning}</p>
                      ))}
                    </>
                  )}
                </div>
              </div>
            )}

            {canWrite && (
              <div className="card">
                <div className="card__header">
                  New customer connection
                  <span className="subtle" style={{ textTransform: 'none' }}>Suggestions only. Nothing changes until you confirm.</span>
                </div>
                <div className="card__body">
                  <CustomerSearch placeholder="Search a new customer to check" onSelect={(customer) => void runConnectionCheck(customer)} />
                  {checkCustomer && <p className="subtle">Checking {checkCustomer.customerName}…</p>}
                  {checkBusy && <p className="subtle">Calculating road distances…</p>}

                  {check && !checkBusy && (
                    <>
                      {visibleSuggestions.length === 0 && (
                        <p className="empty">{check.message ?? 'No suitable existing route found for this customer.'}</p>
                      )}
                      {visibleSuggestions.map((s) => (
                        <div key={s.routeId} className="route-suggestion" style={{ borderLeftColor: routeColour(s.routeId) }}>
                          <div className="route-suggestion__title">
                            <strong>New customer can be connected to {s.routeName}.</strong>
                          </div>
                          <dl className="route-suggestion__facts">
                            <dt>Nearest route stop</dt><dd>{s.nearestStopLabel} · {km(s.roadDistanceToStopMeters)} by road</dd>
                            <dt>Extra distance</dt><dd>{km(s.additionalDistanceMeters)} · about {minutes(s.additionalDurationSeconds)}</dd>
                            <dt>Insert</dt><dd>Stop {s.suggestedInsertPosition}, between {s.insertAfterLabel} and {s.insertBeforeLabel}</dd>
                            <dt>Route after insert</dt><dd>{km(s.updatedTotalDistanceMeters)} · {minutes(s.updatedTotalDurationSeconds)} · {s.stopCountAfterInsert} stops</dd>
                          </dl>
                          {canWrite && (
                            <div className="route-suggestion__actions">
                              <button type="button" className="btn btn--sm" onClick={() => void addToRoute(s)}>Add to Existing Route</button>
                              <button
                                type="button"
                                className="btn btn--secondary btn--sm"
                                onClick={() => setIgnored((prev) => new Set(prev).add(s.routeId))}
                              >
                                Ignore Suggestion
                              </button>
                            </div>
                          )}
                        </div>
                      ))}
                      <p className="subtle">
                        Checked {check.evaluatedRoutes} of {check.enabledRoutes} enabled routes. Limits: stop within {km(check.rules.maxStopDistanceMeters)}, extra {km(check.rules.maxAdditionalDistanceMeters)}, up to {check.rules.maxStops} stops, up to {check.rules.maxDurationMinutes} min.
                      </p>
                    </>
                  )}
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  )
}
