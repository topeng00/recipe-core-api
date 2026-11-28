FROM python:3.11-slim

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api_server.py recipe_extractor.py ./

CMD ["sh", "-c", "if [ -n \"$FB_COOKIES\" ]; then printf '%s' \"$FB_COOKIES\" > /app/cookies.txt; fi && uvicorn api_server:app --host 0.0.0.0 --port ${PORT:-8000}"]