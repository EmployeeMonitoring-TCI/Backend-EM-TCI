FROM python:3.11-slim

WORKDIR /app
ENV APP_FILE_STORAGE_DIR=/app/uploads
VOLUME ["/app/uploads"]

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential cmake \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 12046

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "12046"]
