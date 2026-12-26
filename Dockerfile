FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /srv

# Copied first so Docker reuses this layer when only our code changes.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY scripts ./scripts

RUN useradd --no-create-home appuser
USER appuser

EXPOSE 8000
CMD ["bash", "scripts/start.sh"]
