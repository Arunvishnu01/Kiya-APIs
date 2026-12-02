from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.core.config import settings
from app.core.database import engine, Base
from app.api.v1.router import api_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: create tables (dev only — use Alembic in production)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text(
            "ALTER TABLE meal_submissions ADD COLUMN IF NOT EXISTS description TEXT"
        ))
        await conn.execute(text(
            "ALTER TABLE meal_submissions ALTER COLUMN scheduled_meal_id DROP NOT NULL"
        ))
        await conn.execute(text(
            "ALTER TABLE meal_submissions ADD COLUMN IF NOT EXISTS meal_type VARCHAR(25)"
        ))
        await conn.execute(text(
            "ALTER TABLE meal_submissions ADD COLUMN IF NOT EXISTS meal_title VARCHAR(150)"
        ))
        await conn.execute(text(
            "ALTER TABLE meal_submissions ADD COLUMN IF NOT EXISTS meal_date DATE"
        ))
        await conn.execute(text(
            "ALTER TABLE user_profiles ADD COLUMN IF NOT EXISTS avatar_style VARCHAR(20)"
        ))
    yield
    # Shutdown
    await engine.dispose()


app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.VERSION,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    docs_url=f"{settings.API_V1_STR}/docs",
    redoc_url=f"{settings.API_V1_STR}/redoc",
    lifespan=lifespan,
)
Path("uploads/meal_submissions").mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory="uploads"), name="uploads")

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.BACKEND_CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include all v1 routes
app.include_router(api_router, prefix=settings.API_V1_STR)


@app.get("/health", tags=["health"])
async def health_check():
    return {
        "status": "healthy",
        "app": settings.PROJECT_NAME,
        "version": settings.VERSION,
        "env": settings.APP_ENV,
    }
