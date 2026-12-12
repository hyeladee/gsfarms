FROM python:3.12-slim AS builder
ENV PIPENV_VENV_IN_PROJECT=1
WORKDIR /app
RUN pip install --no-cache-dir pipenv
COPY Pipfile Pipfile.lock ./
RUN pipenv install --deploy

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    WEB_CONCURRENCY=1
RUN useradd -r -m -s /usr/sbin/nologin app
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY . .
# Settings now refuse to load without these, so give collectstatic throwaway
# values. They exist only for this one build command and are never used at runtime.
RUN SECRET_KEY="build-only-throwaway-key-never-used-at-runtime-0123456789" \
    ALLOWED_HOSTS="localhost" \
    DATABASE_URL="postgres://build:build@localhost:5432/build" \
    python manage.py collectstatic --noinput
USER app
EXPOSE 8000
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--threads", "4", "--worker-tmp-dir", "/dev/shm", "config.wsgi:application"]
