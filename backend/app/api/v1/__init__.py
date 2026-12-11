from fastapi import APIRouter

from app.crm.router import router as contacts_router
from app.api.v1 import (
    admin,
    auth,
    customers,
    geocoding,
    imports,
    map_dashboard,
    reports,
    route_planner,
    service_locations,
    serviceability,
    stream,
)

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(customers.router)
api_router.include_router(service_locations.router)
api_router.include_router(serviceability.router)
api_router.include_router(geocoding.router)
api_router.include_router(map_dashboard.router)
api_router.include_router(admin.router)
api_router.include_router(imports.router)
api_router.include_router(reports.router)
api_router.include_router(route_planner.router)
api_router.include_router(stream.router)
api_router.include_router(contacts_router)

__all__ = ["api_router"]
