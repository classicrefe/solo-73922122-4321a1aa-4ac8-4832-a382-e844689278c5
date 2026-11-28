FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py ./
COPY templates/ ./templates/

ENV DATA_DIR=/data
EXPOSE 8000

CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--threads", "8", "--timeout", "120", "app:app"]
