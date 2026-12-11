"""Collect all routers; make new endpoints visible by including their routers here."""

from fastapi import APIRouter

from app.routers import health, scans

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(scans.router)
