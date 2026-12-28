import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'

import { api, ApiError } from '../api/client'
import { CustomerForm } from '../components/CustomerForm'
import { OperationsMap, type FocusedCustomer } from '../components/OperationsMap'
import { validCoordinates } from '../lib/coordinates'
import { RoutePreviewPanel } from '../components/RoutePreviewPanel'
import { QuickAddLocationForm } from '../components/QuickAddLocationForm'
import { ServiceabilityResultPanel } from '../components/ServiceabilityResultPanel'
import { StatusBadge } from '../components/StatusBadge'
import { useLiveEvents } from '../hooks/useLiveEvents'
import type {
  Customer,
  DashboardMetrics,
  MapOperations,
  ServiceabilityCheck,
  ServiceabilityResult,
  RouteOriginKind,
  RoutePreviewResult,
} from '../types/api'

interface Props {
  canCreate: boolean
  canAdjustLocation: boolean
  canDeleteChecks: boolean
  canManageWarehouses: boolean
  canManageServiceLocations: boolean
  onStreamState: (connected: boolean) => void
}

// A customer passed from the Customer Directory in router state (sheet coordinates).
// Only a name and a valid latitude/longitude are accepted.
function focusFromRouteState(state: unknown): FocusedCustomer | null {
  const focus = (state as { focus?: Partial<FocusedCustomer> } | null)?.focus
  if (!focus || typeof focus.name !== 'string') return null
  const point = validCoordinates(focus.latitude, focus.longitude)
  if (!point) return null
  return {
    id: null,
    name: focus.name,
    company: typeof focus.company === 'string' ? focus.company : null,
    customerRef: typeof focus.customerRef === 'string' ? focus.customerRef : null,
    address: typeof focus.address === 'string' && focus.address.trim() ? focus.address : null,
    latitude: point.latitude,
    longitude: point.longitude,
  }
}

export function DashboardPage({
  canCreate,
  canAdjustLocation,
  canDeleteChecks,
  canManageWarehouses,
  canManageServiceLocations,
  onStreamState,
}: Props) {
  const [mapData, setMapData] = useState<MapOperations | null>(null)
  const [metrics, setMetrics] = useState<DashboardMetrics | null>(null)
  const [checks, setChecks] = useState<ServiceabilityCheck[]>([])
  const [result, setResult] = useState<ServiceabilityResult | null>(null)
  const [activeCustomer, setActiveCustomer] = useState<Customer | null>(null)
  // Two points, deliberately separate. `draftPoint` is what the MAP shows and
  // what the route is drawn from; `formPoint` is what the FORM is editing.
  // After a create they diverge: the map keeps the new customer's marker while
  // the form is cleared for the next entry.
  const [draftPoint, setDraftPoint] = useState<{
    latitude: number
    longitude: number
  } | null>(null)
  const [formPoint, setFormPoint] = useState<{
    latitude: number
    longitude: number
  } | null>(null)
  // Two more points, entirely separate from draftPoint/formPoint (the
  // customer-creation flow): one per quick-add form below, so the warehouse
  // and service location forms each keep their own pin on the shared map
  // instead of fighting over a single marker.
  const [warehouseDraftPoint, setWarehouseDraftPoint] = useState<{
    latitude: number
    longitude: number
  } | null>(null)
  const [serviceDraftPoint, setServiceDraftPoint] = useState<{
    latitude: number
    longitude: number
  } | null>(null)
  const [checking, setChecking] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [pendingMove, setPendingMove] = useState(false)
  const [customerFormKey, setCustomerFormKey] = useState(0)
  const [selectedLocation, setSelectedLocation] = useState<{
    latitude: number
    longitude: number
    address: string
  } | null>(null)
  const [routePreview, setRoutePreview] = useState<RoutePreviewResult | null>(null)
  const [routeLoading, setRouteLoading] = useState(false)
  const [routeError, setRouteError] = useState<string | null>(null)
  const [searchRadiusKm, setSearchRadiusKm] = useState(25)
  const [candidateLimitPerType, setCandidateLimitPerType] = useState(4)
  const [routeVisibility, setRouteVisibility] = useState({ WAREHOUSE: true, CUSTOMER: true })
  const [selectedRoutes, setSelectedRoutes] = useState<Record<RouteOriginKind, string | null>>({ WAREHOUSE: null, CUSTOMER: null })
  const [highlightedRouteId, setHighlightedRouteId] = useState<string | null>(null)
  const [routeTargetCustomerId, setRouteTargetCustomerId] = useState<string | null>(null)
  const [routeRefreshRevision, setRouteRefreshRevision] = useState(0)
  const routeRequestId = useRef(0)

  // The customer chosen in the Customer Directory. Its latitude and longitude come
  // from the linked sheet and arrive in router state; the app database is not used.
  const location = useLocation()
  const navigate = useNavigate()
  const focusCustomer = useMemo(() => focusFromRouteState(location.state), [location.state])
  const addDirectoryCustomer = Boolean(
    (location.state as { addLocation?: boolean } | null)?.addLocation && focusCustomer,
  )
  const [directoryLocationType, setDirectoryLocationType] = useState<'warehouse' | 'service'>('service')
  const [directoryLocationSaving, setDirectoryLocationSaving] = useState(false)
  const [directoryLocationError, setDirectoryLocationError] = useState<string | null>(null)
  const [directoryLocationNotice, setDirectoryLocationNotice] = useState<string | null>(null)

  const clearFocus = useCallback(() => {
    navigate('/dashboard', { replace: true })
  }, [navigate])

  const saveDirectoryCustomerAsLocation = async () => {
    if (!focusCustomer) return
    const point = validCoordinates(focusCustomer.latitude, focusCustomer.longitude)
    if (!point) {
      setDirectoryLocationError('The sheet coordinates are invalid. Search the customer again or correct the sheet row.')
      return
    }
    const canWrite = directoryLocationType === 'warehouse' ? canManageWarehouses : canManageServiceLocations
    if (!canWrite) {
      setDirectoryLocationError(`Your role cannot add ${directoryLocationType === 'warehouse' ? 'warehouses' : 'service locations'}.`)
      return
    }
    setDirectoryLocationSaving(true)
    setDirectoryLocationError(null)
    try {
      const code = `${directoryLocationType === 'warehouse' ? 'WH' : 'SRV'}-DIR-${crypto.randomUUID().slice(0, 8).toUpperCase()}`
      if (directoryLocationType === 'warehouse') {
        await api.createWarehouse({
          warehouseCode: code,
          warehouseName: focusCustomer.name,
          address: focusCustomer.address ?? undefined,
          latitude: point.latitude,
          longitude: point.longitude,
        })
      } else {
        await api.createServiceLocation({
          serviceCode: code,
          locationName: focusCustomer.name,
          address: focusCustomer.address ?? undefined,
          latitude: point.latitude,
          longitude: point.longitude,
        })
      }
      setDirectoryLocationNotice(`${focusCustomer.name} was added as a ${directoryLocationType === 'warehouse' ? 'Warehouse' : 'Service Location'}.`)
      navigate('/dashboard', { replace: true, state: { focus: focusCustomer } })
      await refresh()
    } catch (exception) {
      setDirectoryLocationError(exception instanceof ApiError ? exception.message : 'Could not add this location. Please retry.')
    } finally {
      setDirectoryLocationSaving(false)
    }
  }

  const destinationLatitude = draftPoint?.latitude ?? null
  const destinationLongitude = draftPoint?.longitude ?? null
  const destinationAddress = activeCustomer?.formattedAddress ?? activeCustomer?.address ?? selectedLocation?.address ?? null
  const destinationAddressRef = useRef(destinationAddress)
  destinationAddressRef.current = destinationAddress

  useEffect(() => {
    setRoutePreview((current) => current ? { ...current, destinationAddress } : current)
  }, [destinationAddress])

  useEffect(() => {
    const requestId = ++routeRequestId.current
    if (destinationLatitude == null || destinationLongitude == null) {
      setRoutePreview(null)
      setRouteError(null)
      setRouteLoading(false)
      return
    }

    setRoutePreview(null)
    setRouteError(null)
    setRouteLoading(true)
    let controller: AbortController | null = null
    const timer = window.setTimeout(async () => {
      controller = new AbortController()
      try {
        const response = await api.previewRoutes(
          destinationLatitude,
          destinationLongitude,
          routeTargetCustomerId,
          searchRadiusKm,
          candidateLimitPerType,
          destinationAddressRef.current,
          controller.signal,
        )
        if (routeRequestId.current === requestId) {
          setRoutePreview({ ...response, destinationAddress: destinationAddressRef.current })
        }
      } catch (exception) {
        if (routeRequestId.current === requestId && !controller.signal.aborted) {
          setRoutePreview(null)
          setRouteError(exception instanceof ApiError ? exception.message : 'Unable to calculate driving routes. Please retry.')
        }
      } finally {
        if (routeRequestId.current === requestId) setRouteLoading(false)
      }
    }, 500)
    return () => {
      window.clearTimeout(timer)
      controller?.abort()
    }
  }, [destinationLatitude, destinationLongitude, routeTargetCustomerId, searchRadiusKm, candidateLimitPerType, routeRefreshRevision])

  useEffect(() => {
    if (!routePreview) {
      setSelectedRoutes({ WAREHOUSE: null, CUSTOMER: null })
      setHighlightedRouteId(null)
      return
    }
    setSelectedRoutes((current) => {
      const choose = (kind: RouteOriginKind) => {
        const routes = routePreview.routes.filter((route) => route.origin.kind === kind)
        const nearestCustomerRoutes = kind === 'CUSTOMER' && routePreview.nearestCustomer
          ? routes.filter((route) => route.origin.id === routePreview.nearestCustomer?.id)
          : []
        // A new destination can change which customer is nearest. Always make
        // that origin the default for a fresh preview; manual route selection
        // remains stable until the next preview arrives.
        if (nearestCustomerRoutes.length > 0) {
          let nearestRoute = nearestCustomerRoutes[0]
          for (const route of nearestCustomerRoutes.slice(1)) {
            if (route.distanceMeters < nearestRoute.distanceMeters) nearestRoute = route
          }
          return nearestRoute.id
        }
        if (routes.some((route) => route.id === current[kind])) return current[kind]
        const choices = routes
        let shortest = choices[0]
        for (const route of choices.slice(1)) if (route.distanceMeters < shortest.distanceMeters) shortest = route
        return shortest?.id ?? null
      }
      return { WAREHOUSE: choose('WAREHOUSE'), CUSTOMER: choose('CUSTOMER') }
    })
  }, [routePreview])
  const refresh = useCallback(async () => {
    try {
      const [map, dashboardMetrics, history] = await Promise.all([
        api.mapOperations({ customer_limit: 200 }),
        api.dashboardMetrics(),
        api.listChecks({ page_size: 15 }),
      ])
      setMapData(map)
      setMetrics(dashboardMetrics)
      setChecks(history.items)
      setError(null)
    } catch (exception) {
      setError((exception as Error).message)
    }
  }, [])

  const deleteMapLocation = useCallback(async (
    kind: 'warehouse' | 'service',
    id: string,
    name: string,
  ) => {
    const type = kind === 'warehouse' ? 'warehouse' : 'service location'
    if (!window.confirm(`Remove "${name}" from active ${type}s? Historical records will be kept.`)) return
    setError(null)
    try {
      if (kind === 'warehouse') await api.deleteWarehouse(id)
      else await api.deleteServiceLocation(id)
      await refresh()
    } catch (exception) {
      setError(exception instanceof ApiError ? exception.message : `Could not remove this ${type}. Please retry.`)
    }
  }, [refresh])

  useEffect(() => {
    void refresh()
  }, [refresh])

  // Live updates. A dashboard that needs a manual refresh to show a colleague's
  // decision is not a live map (brief section 7).
  const { connected } = useLiveEvents(true, (event) => {
    if (
      event.type === 'check.completed' ||
      event.type === 'check.error' ||
      event.type === 'customer.created' ||
      event.type === 'service_location.updated' ||
      event.type === 'import.completed'
    ) {
      void refresh()
    }
  })

  useEffect(() => {
    onStreamState(connected)
  }, [connected, onStreamState])

  const handleCreated = (response: {
    customer: Customer
    serviceability: ServiceabilityResult | null
  }) => {
    setActiveCustomer(response.customer)
    setRouteTargetCustomerId(response.customer.id)
    setResult(response.serviceability)
    if (response.customer.latitude != null && response.customer.longitude != null) {
      setDraftPoint({
        latitude: response.customer.latitude,
        longitude: response.customer.longitude,
      })
    } else setDraftPoint(null)
    // The form has been cleared; do not let the map's point refill its
    // coordinate fields.
    setFormPoint(null)
    setSelectedLocation(null)
    setCustomerFormKey((key) => key + 1)
    setPendingMove(false)
    void refresh()
  }

  // Brief section 14: the operator drags the marker, then confirms, and the
  // check re-runs against the corrected position.
  const confirmMovedLocation = async () => {
    if (!activeCustomer || !draftPoint) return
    setChecking(true)
    setError(null)
    try {
      const updated = await api.updateCustomerLocation(
        activeCustomer.id,
        draftPoint.latitude,
        draftPoint.longitude,
        'Location confirmed on map by operator',
      )
      setResult(updated)
      setPendingMove(false)
      void refresh()
    } catch (exception) {
      setError(
        exception instanceof ApiError
          ? `${exception.message}${exception.requestId ? ` (request ${exception.requestId})` : ''}`
          : (exception as Error).message,
      )
    } finally {
      setChecking(false)
    }
  }

  const retryCheck = async () => {
    if (!activeCustomer) return
    setChecking(true)
    try {
      setResult(await api.runCheck(activeCustomer.id, true))
      void refresh()
    } catch (exception) {
      setError((exception as Error).message)
    } finally {
      setChecking(false)
    }
  }

  const deleteCheck = async (id: string) => {
    if (
      !window.confirm(
        'Delete this check and remove its customer marker from the map permanently?',
      )
    ) return
    try {
      const deletedCheck = checks.find((check) => check.id === id)
      await api.deleteCheck(id)
      if (deletedCheck?.customerId && deletedCheck.customerId === activeCustomer?.id) {
        setActiveCustomer(null)
        setRouteTargetCustomerId(null)
        setDraftPoint(null)
        setFormPoint(null)
        setSelectedLocation(null)
        setResult(null)
        setPendingMove(false)
      }
      await refresh()
    } catch (exception) {
      setError((exception as Error).message)
    }
  }

  const handleMapLocation = useCallback(
    (latitude: number, longitude: number, selectingNewCustomer = false) => {
      setDraftPoint({ latitude, longitude })
      setResult(null)
      if (activeCustomer && !selectingNewCustomer) {
        setRouteTargetCustomerId(activeCustomer.id)
        setPendingMove(true)
        return
      }

      setActiveCustomer(null)
      setRouteTargetCustomerId(null)
      setPendingMove(false)
      setFormPoint({ latitude, longitude })
      // Show the selected point immediately, even if reverse geocoding is
      // temporarily unavailable. The address is replaced when the lookup
      // succeeds, so the form never appears disconnected from the marker.
      setSelectedLocation({
        latitude,
        longitude,
        address: `Selected map location: ${latitude.toFixed(6)}, ${longitude.toFixed(6)}`,
      })
      void (async () => {
        try {
          const location = await api.reverseGeocode(latitude, longitude)
          setSelectedLocation({ latitude, longitude, address: location.formattedAddress })
        } catch (exception) {
          setError((exception as Error).message)
        }
      })()
    },
    [activeCustomer],
  )

  // Preview checks (no linked customer) are permanent audit history, but not
  // relevant to show alongside live customer activity on this dashboard.
  const linkedChecks = checks.filter((check) => check.customerId)
  return (
    <div className="layout">
      {/* ---------------- Left column ---------------- */}
      <div className="column">
        <div className="card">
          <div className="card__header">New customer</div>
          <div className="card__body">
            {canCreate ? (
              <CustomerForm
                key={customerFormKey}
                onCreated={handleCreated}
                onDraftPoint={(point) => {
                  setResult(null)
                  setRouteTargetCustomerId(null)
                  setActiveCustomer(null)
                  setPendingMove(false)
                  setSelectedLocation(null)
                  setDraftPoint(point)
                  setFormPoint(point)
                }}
                formPoint={formPoint}
                selectedLocation={selectedLocation}
              />
            ) : (
              <p className="muted" style={{ margin: 0 }}>
                Your role has read-only access. Contact an administrator if you need to
                create customers.
              </p>
            )}
          </div>
        </div>

        <div className="card">
          <div className="card__header">
            Serviceability result
            {metrics && (
              <span className="subtle" style={{ textTransform: 'none' }}>
                limit {(metrics.thresholdMeters / 1000).toFixed(2)} km
              </span>
            )}
          </div>
          <div className="card__body">
            {error && (
              <div className="alert alert--error" role="alert">
                <span aria-hidden="true">⚠</span>
                <div className="alert__body">{error}</div>
              </div>
            )}
            <ServiceabilityResultPanel
              result={result}
              loading={checking}
              onRetry={retryCheck}
              routePreview={routePreview}
              routePreviewLoading={routeLoading}
              routePreviewError={routeError}
            />
            {pendingMove && activeCustomer && canAdjustLocation && (
              <div className="row" style={{ marginTop: 13 }}>
                <button
                  type="button"
                  className="btn"
                  onClick={confirmMovedLocation}
                  disabled={checking}
                >
                  Confirm location & recalculate
                </button>
                <span className="subtle">
                  Marker moved to {draftPoint?.latitude.toFixed(6)},{' '}
                  {draftPoint?.longitude.toFixed(6)}
                </span>
              </div>
            )}
          </div>
        </div>
      </div>

      {/* ---------------- Right column ---------------- */}
      <div className="column">
        <div className="card">
          <div className="card__header">Today</div>
          <div className="card__body">
            <div className="metrics">
              <Metric label="New customers" value={metrics?.newCustomers} />
              <Metric
                label="Service available"
                value={metrics?.serviceAvailable}
                tone="ok"
              />
              <Metric
                label="Not available"
                value={metrics?.serviceNotAvailable}
                tone="bad"
              />
              <Metric
                label="Verification req."
                value={metrics?.locationVerificationRequired}
                tone="warn"
              />
              <Metric
                label="Route errors"
                value={metrics?.routeCalculationErrors}
                tone="warn"
              />
              <Metric
                label="Avg. road distance"
                value={
                  metrics?.averageDistanceMeters != null
                    ? `${(metrics.averageDistanceMeters / 1000).toFixed(2)} km`
                    : '—'
                }
              />
            </div>
          </div>
        </div>

        <div className="card">
          <div className="card__header">
            Live operations map
            <span className="subtle" style={{ textTransform: 'none' }}>
              {mapData
                ? `${mapData.serviceLocations.length} service locations · ${mapData.customers.length} customers`
                : 'loading…'}
            </span>
          </div>
          <div className="card__body card__body--flush">
            {directoryLocationNotice && !addDirectoryCustomer && (
              <div className="alert alert--ok" role="status" style={{ margin: 12 }}>
                {directoryLocationNotice}
                <button type="button" className="btn btn--secondary btn--sm" style={{ marginLeft: 12 }} onClick={() => setDirectoryLocationNotice(null)}>Dismiss</button>
              </div>
            )}
            {addDirectoryCustomer && focusCustomer && (
              <section className="directory-location-add" aria-labelledby="directory-location-title">
                <div>
                  <strong id="directory-location-title">Add {focusCustomer.name} as a location</strong>
                  <div className="subtle">Using the coordinates from the connected sheet: {focusCustomer.latitude.toFixed(6)}, {focusCustomer.longitude.toFixed(6)}</div>
                </div>
                <label className="field directory-location-add__type">
                  <span>Location type</span>
                  <select value={directoryLocationType} disabled={directoryLocationSaving} onChange={(event) => { setDirectoryLocationType(event.target.value as 'warehouse' | 'service'); setDirectoryLocationError(null) }}>
                    <option value="warehouse">Warehouse</option>
                    <option value="service">Service Location</option>
                  </select>
                </label>
                <button type="button" className="btn" disabled={directoryLocationSaving} onClick={() => void saveDirectoryCustomerAsLocation()}>
                  {directoryLocationSaving ? <><span className="spinner" aria-hidden="true" /> Saving</> : `Save ${directoryLocationType === 'warehouse' ? 'Warehouse' : 'Service Location'}`}
                </button>
                <button type="button" className="btn btn--secondary" disabled={directoryLocationSaving} onClick={() => navigate('/dashboard', { replace: true, state: { focus: focusCustomer } })}>Cancel</button>
                {directoryLocationError && <div className="alert alert--error directory-location-add__message" role="alert">{directoryLocationError}</div>}
              </section>
            )}
            <OperationsMap
              canManageWarehouses={canManageWarehouses}
              canManageServiceLocations={canManageServiceLocations}
              onDeleteLocation={(kind, id, name) => void deleteMapLocation(kind, id, name)}
              focusCustomer={focusCustomer}
              onClearFocus={clearFocus}
              data={mapData}
              result={result}
              draftPoint={draftPoint}
              routePreview={routePreview}
              selectedRoutes={selectedRoutes}
              routeVisibility={routeVisibility}
              highlightedRouteId={highlightedRouteId}
              draggable={canAdjustLocation}
              onDragEnd={(latitude, longitude) => {
                handleMapLocation(latitude, longitude)
              }}
              onMapClick={(latitude, longitude) => {
                handleMapLocation(latitude, longitude, true)
              }}
              editorPoints={[
                warehouseDraftPoint && {
                  id: 'warehouse-draft',
                  kind: 'warehouse' as const,
                  ...warehouseDraftPoint,
                },
                serviceDraftPoint && {
                  id: 'service-draft',
                  kind: 'service' as const,
                  ...serviceDraftPoint,
                },
              ].filter((point): point is NonNullable<typeof point> => point != null)}
              onEditorDragEnd={(id, latitude, longitude) => {
                if (id === 'warehouse-draft') setWarehouseDraftPoint({ latitude, longitude })
                else if (id === 'service-draft') setServiceDraftPoint({ latitude, longitude })
              }}
            />
            <RoutePreviewPanel
              result={routePreview}
              loading={routeLoading}
              error={routeError}
              searchRadiusKm={searchRadiusKm}
              candidateLimitPerType={candidateLimitPerType}
              visibility={routeVisibility}
              selectedRoutes={selectedRoutes}
              highlightedRouteId={highlightedRouteId}
              onSearchRadiusChange={setSearchRadiusKm}
              onCandidateLimitChange={setCandidateLimitPerType}
              onVisibilityChange={(kind, visible) => setRouteVisibility((current) => ({ ...current, [kind]: visible }))}
              onRouteChange={(kind, routeId) => setSelectedRoutes((current) => ({ ...current, [kind]: routeId }))}
              onHighlight={setHighlightedRouteId}
              onRefresh={() => setRouteRefreshRevision((revision) => revision + 1)}
              onClear={() => {
                routeRequestId.current += 1
                setRoutePreview(null)
                setRouteError(null)
                setRouteLoading(false)
              }}
            />
          </div>
        </div>

        <div className="card">
          <div className="card__header">
            Recent serviceability checks
            <button
              type="button"
              className="btn btn--secondary btn--sm"
              onClick={() => void refresh()}
            >
              Refresh
            </button>
          </div>
          <div className="card__body card__body--flush">
            {/* Preview checks (no linked customer -- either a plain address
                lookup, or a customer that was since deleted) are permanent
                audit history, but not useful to show alongside live customer
                activity here. They're never removed from the database, only
                from this particular list. */}
            {linkedChecks.length === 0 ? (
              <div className="empty">No serviceability checks recorded yet.</div>
            ) : (
              <div className="table-wrap">
                <table className="data">
                  <thead>
                    <tr>
                      <th>Time</th>
                      <th>Customer</th>
                      <th>Nearest service</th>
                      <th className="num">Road distance</th>
                      <th className="num">Limit</th>
                      <th>Result</th>
                      <th>By</th>
                      {canDeleteChecks && <th aria-label="Actions" />}
                    </tr>
                  </thead>
                  <tbody>
                    {linkedChecks.map((check) => (
                      <tr key={check.id}>
                        <td className="subtle">
                          {new Date(check.createdAt).toLocaleTimeString([], {
                            hour: '2-digit',
                            minute: '2-digit',
                          })}
                        </td>
                        <td>
                          <div>{check.customerName ?? '(preview)'}</div>
                          <div className="code subtle">{check.customerCode ?? '—'}</div>
                        </td>
                        <td className="code">{check.nearestServiceCode ?? '—'}</td>
                        <td className="num">
                          {check.distanceKm != null
                            ? `${check.distanceKm.toFixed(2)} km`
                            : '—'}
                        </td>
                        <td className="num subtle">
                          {(check.thresholdMeters / 1000).toFixed(2)} km
                        </td>
                        <td>
                          <ResultCell result={check.result} />
                        </td>
                        <td className="subtle">{check.createdByLabel}</td>
                        {canDeleteChecks && (
                          <td>
                            <button
                              type="button"
                              className="btn btn--secondary btn--sm"
                              onClick={() => void deleteCheck(check.id)}
                              title="Delete the customer and its map marker"
                              aria-label={`Delete customer ${check.customerName ?? ''}`}
                            >
                              Delete
                            </button>
                          </td>
                        )}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>

        <div className="card">
          <div className="card__header">
            Locations
            <Link to="/locations" className="btn btn--secondary btn--sm">
              Manage all locations
            </Link>
          </div>
          <div className="card__body">
            <QuickAddLocationForm
              kind="warehouse"
              canWrite={canManageWarehouses}
              point={warehouseDraftPoint}
              onPointChange={setWarehouseDraftPoint}
              onCreated={refresh}
            />
            <QuickAddLocationForm
              kind="service"
              canWrite={canManageServiceLocations}
              point={serviceDraftPoint}
              onPointChange={setServiceDraftPoint}
              onCreated={refresh}
            />
          </div>
        </div>
      </div>
    </div>
  )
}

function Metric({
  label,
  value,
  tone,
}: {
  label: string
  value: number | string | undefined
  tone?: 'ok' | 'bad' | 'warn'
}) {
  return (
    <div className={`metric${tone ? ` metric--${tone}` : ''}`}>
      <div className="metric__value">{value ?? '—'}</div>
      <div className="metric__label">{label}</div>
    </div>
  )
}

/** Audit results map onto the same visual vocabulary as customer statuses. */
function ResultCell({ result }: { result: string }) {
  const map: Record<string, { tone: string; glyph: string; label: string }> = {
    AVAILABLE: { tone: 'available', glyph: '✓', label: 'AVAILABLE' },
    NOT_AVAILABLE: { tone: 'unavailable', glyph: '✕', label: 'NOT AVAILABLE' },
    ROUTE_CALCULATION_ERROR: { tone: 'warning', glyph: '⚠', label: 'ROUTE ERROR' },
    NO_SERVICE_LOCATION_IN_RANGE: {
      tone: 'warning',
      glyph: '⚠',
      label: 'NONE IN RANGE',
    },
    LOCATION_VERIFICATION_REQUIRED: {
      tone: 'warning',
      glyph: '⚑',
      label: 'VERIFY LOCATION',
    },
  }
  const presentation = map[result] ?? { tone: 'neutral', glyph: '•', label: result }
  return (
    <span className={`status status--${presentation.tone}`}>
      <span className="status__glyph" aria-hidden="true">
        {presentation.glyph}
      </span>
      {presentation.label}
    </span>
  )
}

export { StatusBadge }
