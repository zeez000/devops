FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY detective ./detective
RUN useradd --system --uid 10001 detective && mkdir /data && chown detective /data
USER detective
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DD_DATA_DIR=/data
VOLUME /data
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/healthz', timeout=4)"]
CMD ["uvicorn", "--factory", "detective.app:create_app", "--host", "0.0.0.0", "--port", "8090", "--no-access-log"]
