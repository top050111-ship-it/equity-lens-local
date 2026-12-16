FROM python:3.12-slim
WORKDIR /app

COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt \
    && mkdir -p /var/lib/equity-lens \
    && chown 10001:10001 /var/lib/equity-lens

COPY --chown=10001:10001 backend/*.py backend/
COPY --chown=10001:10001 backend/config.json backend/config.json
COPY --chown=10001:10001 frontend/dist/ frontend/dist/

ENV APP_MODE=web EQUITY_DATA_DIR=/var/lib/equity-lens PYTHONUNBUFFERED=1
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "server:api", "--app-dir", "backend", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
