FROM python:3.12-slim
WORKDIR /app
RUN useradd --system --uid 10001 app && mkdir /data && chown app /data
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY pricing/ pricing/
COPY service/ service/
COPY harness/ harness/
# One uvicorn process per core-ish: quoting is CPU-bound Python, so threads alone share one GIL.
# uvicorn reads WEB_CONCURRENCY; override it in docker-compose.yml / `docker run -e`.
ENV DB_PATH=/data/pricing.db PYTHONUNBUFFERED=1 WEB_CONCURRENCY=2
USER app
EXPOSE 8000
CMD ["uvicorn", "service.app:app", "--host", "0.0.0.0", "--port", "8000"]
