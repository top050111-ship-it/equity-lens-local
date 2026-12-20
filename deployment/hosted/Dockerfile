FROM python:3.12-slim
WORKDIR /srv/equity/backend
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY backend/hosted/requirements.txt ./hosted/requirements.txt
RUN python -m pip install --no-cache-dir -r hosted/requirements.txt
COPY --chown=10001:10001 --chmod=644 backend/*.py ./
COPY --chown=10001:10001 --chmod=644 backend/hosted/*.py ./hosted/
RUN adduser --disabled-password --gecos '' --uid 10001 equity
USER equity
EXPOSE 8000
CMD ["uvicorn", "hosted.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
