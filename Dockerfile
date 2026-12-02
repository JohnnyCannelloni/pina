# pina in one image: the built frontend, served by the fastapi backend.
#
#   docker build -t pina .
#   docker run -p 8080:8080 -e DATABASE_URL=... pina
#
# railway builds this automatically from the repo root and sets PORT.

# --- stage 1: build the frontend --------------------------------------------
FROM node:22-slim AS frontend
WORKDIR /app/frontend

# dependencies first, so they're cached until package-lock.json changes.
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci

COPY frontend/ ./
RUN npm run build

# --- stage 2: the backend, serving the built frontend -----------------------
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app/backend

COPY backend/requirements.txt ./
RUN pip install -r requirements.txt

COPY backend/ ./
# where settings.FRONTEND_DIST_DIR looks by default.
COPY --from=frontend /app/frontend/dist /app/frontend/dist

# don't run as root.
RUN useradd --create-home --uid 1000 pina
USER pina

EXPOSE 8080
CMD ["./start.sh"]
