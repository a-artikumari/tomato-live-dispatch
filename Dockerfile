FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8000
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home tomato && mkdir -p /app/data && chown -R tomato:tomato /app
COPY --chown=tomato:tomato __init__.py main.py config.py schemas.py store.py recovery.py dispatch.py security.py domain.py support.py index.html ./tomato/
FROM runtime AS verify
WORKDIR /check
COPY requirements*.txt ./
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY *.py index.html pytest.ini ./
RUN python -m pytest -q && touch /check/passed

FROM runtime
COPY --from=verify /check/passed /app/tests-passed
USER tomato
EXPOSE 8000
CMD ["sh","-c","uvicorn tomato.main:app --host 0.0.0.0 --port ${PORT:-8000}"]

