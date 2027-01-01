# ocm (backend)

FastAPI API (`ocm.main:app`), Celery app (`ocm.celery_app:celery_app`), SQLAlchemy metadata (`ocm.db`), and Alembic migrations (`src/ocm/migrations`, configured by `alembic.ini`).

Configuration is read from `OCM_`-prefixed environment variables (see `ocm.config.Settings`).

```powershell
uvicorn ocm.main:app --reload
celery -A ocm.celery_app:celery_app worker --loglevel=info
alembic upgrade head
```
