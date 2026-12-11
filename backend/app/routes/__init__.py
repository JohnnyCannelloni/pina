"""http endpoints, one module per area. everything under a trip or destination is scoped to the
caller's guest owner (app/guests.py); someone else's ids answer 404.

    GET    /api/trips                            trips with their destinations
    POST   /api/trips                            start a trip
    GET    /api/trips/{id}                       one trip
    PATCH  /api/trips/{id}                       rename it or change its dates
    DELETE /api/trips/{id}                       delete it with everything in it
    GET    /api/geocode?q=                       find a city to add
    POST   /api/trips/{id}/destinations          add a destination, start its sync
    GET    /api/destinations/{id}                destination + sync progress
    DELETE /api/destinations/{id}                remove it and its saved places
    POST   /api/destinations/{id}/sync           re-run / resume the sync
    GET    /api/destinations/{id}/places         saved places
    POST   /api/destinations/{id}/places         save a map place
    DELETE /api/destinations/{id}/places/{pid}   remove a saved place
    GET    /api/destinations/{id}/nearby         cached osm places in a viewport
    GET    /api/destinations/{id}/search         cached osm places by name
    POST   /api/destinations/{id}/ask            ask pina: a question -> places
"""

from fastapi import APIRouter

from app.routes import ask_pina, destinations, nearby, places, trips

router = APIRouter(prefix="/api")
for module in (trips, destinations, places, nearby, ask_pina):
    router.include_router(module.router)
