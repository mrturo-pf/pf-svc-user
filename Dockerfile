FROM python:3.12-slim

WORKDIR /app

RUN apt-get update \
    && apt-get upgrade --yes \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir .

RUN useradd --no-create-home --shell /bin/false appuser
USER appuser

EXPOSE 8080
CMD ["uvicorn", "user_service.api:app", "--host", "0.0.0.0", "--port", "8080"]
