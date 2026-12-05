import { useEffect, useRef, useState } from 'react'

import { decodePolyline } from '../lib/polyline'
import type { PlannedRoute, RouteWaypointDraft } from '../types/api'
import { loadGoogleMaps } from './OperationsMap'

/** Route colours. Assigned by position so the same route keeps its colour while the list is unchanged. */
export const ROUTE_COLOURS = ['#2563eb', '#16a34a', '#9333ea', '#ea580c', '#0891b2', '#be185d', '#65a30d', '#4f46e5']

export interface CandidatePoint {
  latitude: number
  longitude: number
  label: string
}

interface Props {
  /** Enabled routes to show as context (only ENABLED routes are passed by the page). */
  routes: PlannedRoute[]
  /** Route ids that take part in the current view; the rest of the list is shown faded. */
  highlightedRouteId?: string | null
  /** The route being edited, drawn on top with its own numbering. */
  editing?: PlannedRoute | null
  /** Manually placed road shaping points for the route being edited. */
  waypoints?: RouteWaypointDraft[]
  candidate?: CandidatePoint | null
  /** Existing warehouses and service locations, shown for context so they can be seen and picked. */
  contextPoints?: { latitude: number; longitude: number; label: string; kind: 'warehouse' | 'service' }[]
  /** Preview-only: a candidate customer location. Dragging it reports the new position once, on release. */
  previewPoint?: { latitude: number; longitude: number; label: string } | null
  /** Preview-only: proposed road routes, drawn dashed so they are never mistaken for saved routes. */
  previewRoutes?: { id: string; name: string; geometry: string | null; colour: string; selected: boolean }[]
  onPreviewDragEnd?: (latitude: number, longitude: number) => void
  /** Points chosen in the editor before a road route is calculated. */
  draftPoints?: { latitude: number; longitude: number; label: string; kind: 'start' | 'stop' | 'end' }[]
  /** When set, map clicks call onMapClick instead of doing nothing. */
  clickMode?: 'off' | 'waypoint' | 'start' | 'end' | 'candidate'
  onMapClick?: (latitude: number, longitude: number) => void
  height?: number
}

type Overlay = { setMap(map: null): void }

export function RoutePlannerMap({
  routes,
  highlightedRouteId = null,
  editing = null,
  waypoints = [],
  candidate = null,
  contextPoints = [],
  previewPoint = null,
  previewRoutes = [],
  onPreviewDragEnd,
  draftPoints = [],
  clickMode = 'off',
  onMapClick,
  height = 460,
}: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null)
  const mapRef = useRef<google.maps.Map | null>(null)
  const overlaysRef = useRef<Overlay[]>([])
  const clickRef = useRef<{ mode: Props['clickMode']; handler: Props['onMapClick'] }>({ mode: 'off', handler: undefined })
  const dragRef = useRef<Props['onPreviewDragEnd']>(undefined)
  dragRef.current = onPreviewDragEnd
  const [error, setError] = useState<string | null>(null)
  const [ready, setReady] = useState(false)

  // Keep the latest click mode/handler without re-creating the map.
  clickRef.current = { mode: clickMode, handler: onMapClick }

  useEffect(() => {
    let cancelled = false
    loadGoogleMaps()
      .then(() => {
        if (cancelled || !containerRef.current || mapRef.current) return
        const map = new window.google!.maps.Map(containerRef.current, {
          center: { lat: 13.0827, lng: 80.2707 },
          zoom: 12,
          mapTypeControl: false,
          streetViewControl: false,
          clickableIcons: false,
          // The wheel scrolls the page; Ctrl+wheel zooms the map. Avoids a scrolling page getting trapped by the map.
          gestureHandling: 'cooperative',
        })
        map.addListener('click', (event) => {
          const { mode, handler } = clickRef.current
          if (mode === 'off' || !handler || !event.latLng) return
          handler(Number(event.latLng.lat().toFixed(6)), Number(event.latLng.lng().toFixed(6)))
        })
        mapRef.current = map
        setReady(true)
      })
      .catch((exception: Error) => setError(exception.message))
    return () => {
      cancelled = true
    }
  }, [])

  useEffect(() => {
    const map = mapRef.current
    if (!ready || !map) return
    const google = window.google!.maps
    for (const overlay of overlaysRef.current) overlay.setMap(null)
    const next: Overlay[] = []
    const bounds = new google.LatLngBounds()
    let hasBounds = false

    const extend = (lat: number, lng: number) => {
      bounds.extend({ lat, lng })
      hasBounds = true
    }

    const numberedMarker = (
      position: { lat: number; lng: number },
      text: string,
      colour: string,
      title: string,
      zIndex: number,
    ) =>
      new google.Marker({
        map,
        position,
        title,
        zIndex,
        label: { text, color: '#ffffff', fontSize: '12px', fontWeight: '700' },
        icon: {
          url: `data:image/svg+xml;charset=UTF-8,${encodeURIComponent(
            `<svg xmlns="http://www.w3.org/2000/svg" width="26" height="26"><circle cx="13" cy="13" r="11" fill="${colour}" stroke="#ffffff" stroke-width="2"/></svg>`,
          )}`,
          scaledSize: new google.Size(26, 26),
          anchor: new google.Point(13, 13),
        },
      })

    // Enabled routes: context layer, one colour each.
    routes.forEach((route, index) => {
      const colour = ROUTE_COLOURS[index % ROUTE_COLOURS.length]
      const faded = highlightedRouteId !== null && route.id !== highlightedRouteId
      if (route.geometry) {
        const path = decodePolyline(route.geometry).map(([lat, lng]) => ({ lat, lng }))
        if (path.length > 1) {
          next.push(new google.Polyline({
            map,
            path,
            strokeColor: colour,
            strokeOpacity: faded ? 0.25 : 0.85,
            strokeWeight: faded ? 3 : 5,
            clickable: false,
            zIndex: faded ? 1 : 2,
          }))
        }
      }
      route.stops.forEach((stop) => {
        extend(stop.latitude, stop.longitude)
        next.push(numberedMarker({ lat: stop.latitude, lng: stop.longitude }, String(stop.position), colour,
          `${route.routeName}: stop ${stop.position} — ${stop.customerName}`, faded ? 1 : 3))
      })
    })

    // The route being edited: drawn on top, with its own numbering.
    if (editing) {
      if (editing.geometry) {
        const path = decodePolyline(editing.geometry).map(([lat, lng]) => ({ lat, lng }))
        if (path.length > 1) {
          next.push(new google.Polyline({
            map,
            path,
            strokeColor: '#0f172a',
            strokeOpacity: 0.9,
            strokeWeight: 6,
            clickable: false,
            zIndex: 10,
          }))
          path.forEach((p) => bounds.extend(p))
          hasBounds = true
        }
      }
      const endpoints = [
        { ref: 'start', point: editing.start, colour: '#15803d', text: 'S', title: `Start: ${editing.start.label}` },
        { ref: 'end', point: editing.end, colour: '#b91c1c', text: 'E', title: `End: ${editing.end.label}` },
      ]
      for (const { point, colour, text, title } of endpoints) {
        extend(point.latitude, point.longitude)
        next.push(numberedMarker({ lat: point.latitude, lng: point.longitude }, text, colour, title, 20))
      }
      editing.stops.forEach((stop) => {
        extend(stop.latitude, stop.longitude)
        next.push(numberedMarker({ lat: stop.latitude, lng: stop.longitude }, String(stop.position), '#0f172a',
          `Stop ${stop.position}: ${stop.customerName}`, 21))
      })
    }

    // Road waypoints are small amber dots: they shape the road but are not stops.
    // Context: warehouses (navy square with W) and service locations (small grey dot).
    for (const point of contextPoints) {
      const warehouse = point.kind === 'warehouse'
      const svg = warehouse
        ? '<svg xmlns="http://www.w3.org/2000/svg" width="26" height="26"><rect x="2" y="2" width="22" height="22" rx="5" fill="#1e3a8a" stroke="#ffffff" stroke-width="2"/><text x="13" y="18" text-anchor="middle" font-family="Arial,sans-serif" font-size="13" font-weight="700" fill="#ffffff">W</text></svg>'
        : '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14"><circle cx="7" cy="7" r="5" fill="#64748b" stroke="#ffffff" stroke-width="2"/></svg>'
      const size = warehouse ? 26 : 14
      next.push(new google.Marker({
        map,
        position: { lat: point.latitude, lng: point.longitude },
        title: `${warehouse ? 'Warehouse' : 'Service location'}: ${point.label}`,
        zIndex: warehouse ? 6 : 4,
        icon: {
          url: `data:image/svg+xml;charset=UTF-8,${encodeURIComponent(svg)}`,
          scaledSize: new google.Size(size, size),
          anchor: new google.Point(size / 2, size / 2),
        },
      }))
    }

    // Preview routes: dashed lines in their own colours. Saved routes are not touched.
    for (const preview of previewRoutes) {
      if (!preview.geometry) continue
      const path = decodePolyline(preview.geometry).map(([lat, lng]) => ({ lat, lng }))
      if (path.length < 2) continue
      next.push(new google.Polyline({
        map,
        path,
        strokeColor: preview.colour,
        strokeOpacity: 0,
        strokeWeight: preview.selected ? 5 : 3,
        clickable: false,
        zIndex: preview.selected ? 15 : 12,
        icons: [{
          icon: { path: 'M 0,-1 0,1', strokeOpacity: 1, scale: preview.selected ? 4 : 3 },
          offset: '0',
          repeat: '14px',
        }],
      }))
    }

    if (previewPoint) {
      extend(previewPoint.latitude, previewPoint.longitude)
      const marker = new google.Marker({
        map,
        position: { lat: previewPoint.latitude, lng: previewPoint.longitude },
        title: `New customer (preview). Drag to move: ${previewPoint.label}`,
        zIndex: 40,
        draggable: true,
        label: { text: 'N', color: '#ffffff', fontSize: '12px', fontWeight: '700' },
        icon: {
          url: `data:image/svg+xml;charset=UTF-8,${encodeURIComponent(
            '<svg xmlns="http://www.w3.org/2000/svg" width="30" height="30"><rect x="6" y="6" width="18" height="18" rx="3" transform="rotate(45 15 15)" fill="#db2777" stroke="#ffffff" stroke-width="2"/></svg>',
          )}`,
          scaledSize: new google.Size(30, 30),
          anchor: new google.Point(15, 15),
        },
      })
      marker.addListener('dragend', (event) => {
        if (!event.latLng) return
        dragRef.current?.(Number(event.latLng.lat().toFixed(6)), Number(event.latLng.lng().toFixed(6)))
      })
      next.push(marker)
    }

    for (const point of draftPoints) {
      extend(point.latitude, point.longitude)
      const colour = point.kind === 'start' ? '#15803d' : point.kind === 'end' ? '#b91c1c' : '#0f172a'
      next.push(numberedMarker({ lat: point.latitude, lng: point.longitude }, point.label, colour,
        point.kind === 'stop' ? `Stop ${point.label}` : point.kind === 'start' ? 'Start' : 'End', 23))
    }

    for (const waypoint of waypoints) {
      next.push(new google.Marker({
        map,
        position: { lat: waypoint.latitude, lng: waypoint.longitude },
        title: 'Road waypoint',
        zIndex: 22,
        icon: {
          url: `data:image/svg+xml;charset=UTF-8,${encodeURIComponent(
            '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14"><circle cx="7" cy="7" r="5" fill="#f59e0b" stroke="#0f172a" stroke-width="2"/></svg>',
          )}`,
          scaledSize: new google.Size(14, 14),
          anchor: new google.Point(7, 7),
        },
      }))
    }

    if (candidate) {
      extend(candidate.latitude, candidate.longitude)
      next.push(numberedMarker({ lat: candidate.latitude, lng: candidate.longitude }, '+', '#dc2626',
        `New customer: ${candidate.label}`, 30))
    }

    overlaysRef.current = next
    if (hasBounds) {
      map.fitBounds(bounds, 48)
    }
  }, [ready, routes, highlightedRouteId, editing, waypoints, candidate, draftPoints, contextPoints, previewPoint, previewRoutes])

  return (
    <div className="route-map">
      {error && (
        <div className="alert alert--error" role="alert" style={{ margin: 12 }}>
          <span aria-hidden="true">⚠</span>
          <div className="alert__body">{error}</div>
        </div>
      )}
      <div
        ref={containerRef}
        className="route-map__canvas"
        style={{ height, cursor: clickMode === 'off' ? undefined : 'crosshair' }}
        aria-label="Route planner map"
      />
      {clickMode !== 'off' && (
        <p className="route-map__hint">
          {clickMode === 'waypoint' && 'Click the map to add a road waypoint on the selected leg.'}
          {clickMode === 'start' && 'Click the map to set the start point.'}
          {clickMode === 'end' && 'Click the map to set the end point.'}
          {clickMode === 'candidate' && 'Click the map to place a new customer location.'}
        </p>
      )}
    </div>
  )
}
