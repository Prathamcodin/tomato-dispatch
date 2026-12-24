FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    OPENBLAS_NUM_THREADS=1
# The last one: our own model (app/support/reader.py) does its sums on one processor. With more threads than processors it takes a hundred times as long.

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

RUN useradd --create-home --uid 10001 appuser && chown appuser /app
COPY --chown=appuser alembic.ini .
COPY --chown=appuser migrations ./migrations
COPY --chown=appuser app ./app
COPY --chown=appuser scripts ./scripts
USER appuser

EXPOSE 8000
# One-service deploys (Railway, Render): migrate, then serve the API with the dispatch worker embedded.
CMD ["sh", "scripts/start.sh"]
