# CHANGE when the factory base image is published: replace this one default with
# git.voidrot.dev/containers/base-python:3.15.2-slim@sha256:<published digest>
ARG BASE_IMAGE=python:3.15.2-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

FROM ${BASE_IMAGE} AS build
ENV UV_PYTHON_DOWNLOADS=never UV_PYTHON_PREFERENCE=only-system UV_LINK_MODE=copy
WORKDIR /app
# Keep in step with uv in mise.toml.
RUN pip install --no-cache-dir uv==0.14.0
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
# .dockerignore is an allowlist of what the app runs.
COPY . .
# Throwaway key for this one command; collectstatic connects to no database. The compiled CSS is committed.
RUN DJANGO_SECRET_KEY=build-only .venv/bin/python manage.py collectstatic --noinput

FROM ${BASE_IMAGE}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PATH=/app/.venv/bin:$PATH DJANGO_MEDIA_ROOT=/data/media
# The only writable paths at run time, besides /tmp: CSV previews and uploaded photos.
RUN useradd --uid 1000 --user-group --no-create-home --shell /usr/sbin/nologin app \
    && install -d -o app -g app /app/var /data/media
WORKDIR /app
COPY --from=build /app ./
USER 1000:1000
EXPOSE 8000
CMD ["uvicorn", "config.asgi:application", "--host", "0.0.0.0", "--port", "8000"]
