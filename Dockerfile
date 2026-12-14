# One image for both the API and the Streamlit UI (different commands in compose).
# Hardened: slim base, non-root user, no build tools left behind, read-only friendly.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin retiq
COPY --chown=root:root app/ app/
COPY --chown=root:root ui/ ui/
COPY --chown=root:root policies/ policies/
COPY --chown=root:root data/seed_data.json /app/seed/seed_data.json
COPY --chown=root:root data/policies/ /app/seed/policies/
RUN mkdir -p /app/var /app/logs && chown retiq:retiq /app/var /app/logs

USER retiq
EXPOSE 8000 8501
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
