FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

EXPOSE 8000
# Shell form so hosts that inject $PORT work; defaults to 8000 (Problem Statement §5 needs /health + /decide).
CMD uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}
