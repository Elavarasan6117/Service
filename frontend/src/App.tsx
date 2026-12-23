import { useEffect, useState } from 'react'
import { NavLink, Navigate, Route, Routes } from 'react-router-dom'

import { api } from './api/client'
import { AdminPage } from './pages/AdminPage'
import { ContactsAdminPage } from './pages/ContactsAdminPage'
import { ContactsPage } from './pages/ContactsPage'
import { DashboardPage } from './pages/DashboardPage'
import { LocationsPage } from './pages/LocationsPage'
import { LoginPage } from './pages/LoginPage'
import { RoutePlannerPage } from './pages/RoutePlannerPage'
import type { User } from './types/api'

export default function App() {
  const [user, setUser] = useState<User | null>(null)
  const [restoring, setRestoring] = useState(true)
  const [streamConnected, setStreamConnected] = useState(false)
  // Mobile/tablet navigation drawer. Has no effect on desktop widths.
  const [menuOpen, setMenuOpen] = useState(false)

  useEffect(() => {
    // A page reload should not force a re-login: the refresh token in storage
    // is exchanged for a fresh access token held only in memory.
    void api.restoreSession().then((restored) => {
      setUser(restored)
      setRestoring(false)
    })
  }, [])

  // While the drawer is open: Escape closes it, the page behind does not scroll,
  // and widening the window back to desktop closes it.
  useEffect(() => {
    if (!menuOpen) return
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setMenuOpen(false)
    }
    const desktop = window.matchMedia('(min-width: 1025px)')
    const onWide = () => {
      if (desktop.matches) setMenuOpen(false)
    }
    const previousOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    document.addEventListener('keydown', onKey)
    desktop.addEventListener('change', onWide)
    return () => {
      document.body.style.overflow = previousOverflow
      document.removeEventListener('keydown', onKey)
      desktop.removeEventListener('change', onWide)
    }
  }, [menuOpen])

  const closeMenu = () => setMenuOpen(false)

  if (restoring) {
    return (
      <div className="login-page">
        <div className="login-card" style={{ textAlign: 'center' }}>
          <span className="spinner" aria-hidden="true" />
          <p className="sub" style={{ marginTop: 12, marginBottom: 0 }}>
            Restoring your session…
          </p>
        </div>
      </div>
    )
  }

  if (!user) return <LoginPage onSignedIn={setUser} />

  const can = (permission: string) => user.permissions.includes(permission)
  const isAdmin = user.role === 'ADMIN'

  return (
    <div className="app">
      <header className="topbar">
        <button
          type="button"
          className="topbar__menu-btn"
          aria-label={menuOpen ? 'Close navigation menu' : 'Open navigation menu'}
          aria-expanded={menuOpen}
          aria-controls="primary-nav"
          onClick={() => setMenuOpen((open) => !open)}
        >
          <span aria-hidden="true">{menuOpen ? '✕' : '☰'}</span>
        </button>
        <span className="topbar__title">CHENNAI SERVICEABILITY OPERATIONS</span>
        <nav id="primary-nav" className={`topbar__nav${menuOpen ? ' topbar__nav--open' : ''}`} aria-label="Main navigation">
          <div className="topbar__drawer-head">
            <span>Menu</span>
            <button type="button" className="topbar__menu-close" aria-label="Close navigation menu" onClick={closeMenu}>
              <span aria-hidden="true">✕</span>
            </button>
          </div>
          <NavLink to="/" end onClick={closeMenu}>Route Planner</NavLink>
          <NavLink to="/dashboard" onClick={closeMenu}>
            Dashboard
          </NavLink>
          <NavLink to="/locations" onClick={closeMenu}>Locations</NavLink>
          {(can('CONTACTS_MANAGE') || can('CONTACTS_SEARCH_BASIC')) && (
            <NavLink to="/contacts" onClick={closeMenu}>Customer Directory</NavLink>
          )}
          {can('CONFIG_READ') && <NavLink to="/admin" onClick={closeMenu}>Administration</NavLink>}
          <div className="topbar__drawer-user">
            {user.fullName}
            <span className="topbar__role">{user.role.replace(/_/g, ' ')}</span>
          </div>
        </nav>
        {menuOpen && <div className="topbar__overlay" aria-hidden="true" onClick={closeMenu} />}
        <div className="topbar__spacer" />
        <span
          className={`stream-pill${streamConnected ? '' : ' stream-pill--down'}`}
          title={
            streamConnected
              ? 'Receiving live updates from the server'
              : 'Live updates disconnected — reconnecting automatically'
          }
        >
          <span className="stream-pill__dot" aria-hidden="true" />
          {streamConnected ? 'Live' : 'Reconnecting'}
        </span>
        <div className="topbar__user">
          {user.fullName}
          <span className="topbar__role">{user.role.replace(/_/g, ' ')}</span>
        </div>
        <button
          type="button"
          className="btn btn--secondary btn--sm"
          onClick={() => void api.logout().then(() => setUser(null))}
        >
          Sign out
        </button>
      </header>

      <Routes>
        <Route
          path="/dashboard"
          element={
            <DashboardPage
              canCreate={can('CUSTOMER_CREATE')}
              canAdjustLocation={can('CUSTOMER_LOCATION_ADJUST')}
              canDeleteChecks={can('AUDIT_DELETE')}
              canManageWarehouses={can('CONFIG_WRITE_GENERAL')}
              canManageServiceLocations={can('SERVICE_LOCATION_WRITE')}
              onStreamState={setStreamConnected}
            />
          }
        />
        <Route
          path="/locations"
          element={
            <LocationsPage
              canManageWarehouses={can('CONFIG_WRITE_GENERAL')}
              canManageServiceLocations={can('SERVICE_LOCATION_WRITE')}
            />
          }
        />
        <Route
          path="/admin"
          element={
            can('CONFIG_READ') ? (
              <AdminPage
                canWriteConfig={
                  can('CONFIG_WRITE_GENERAL') || can('CONFIG_WRITE_THRESHOLD')
                }
                isAdmin={isAdmin}
              />
            ) : (
              <Navigate to="/" replace />
            )
          }
        />
        {/* Route Planner is the home page. /route-planner stays valid for existing links. */}
        <Route
          path="/"
          element={
            <RoutePlannerPage
              canWrite={can('ROUTE_PLAN_WRITE')}
              canDelete={can('ROUTE_PLAN_DELETE')}
              canDeleteCustomers={can('CUSTOMER_DELETE')}
            />
          }
        />
        <Route
          path="/route-planner"
          element={
            <RoutePlannerPage
              canWrite={can('ROUTE_PLAN_WRITE')}
              canDelete={can('ROUTE_PLAN_DELETE')}
              canDeleteCustomers={can('CUSTOMER_DELETE')}
            />
          }
        />
        <Route
          path="/contacts"
          element={
            can('CONTACTS_MANAGE') || can('CONTACTS_SEARCH_BASIC') ? (
              <ContactsPage canManage={can('CONTACTS_MANAGE')} />
            ) : (
              <Navigate to="/" replace />
            )
          }
        />
        <Route
          path="/contacts/admin"
          element={
            can('CONTACTS_MANAGE') ? <ContactsAdminPage /> : <Navigate to="/contacts" replace />
          }
        />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </div>
  )
}
