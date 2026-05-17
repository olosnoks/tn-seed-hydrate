FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1

# Install Python deps (including Playwright) and browser binaries at build time
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps firefox

COPY seed_tn ./seed_tn

CMD ["python", "-m", "seed_tn.main"]
