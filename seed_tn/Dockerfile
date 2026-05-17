FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY seed_tn ./seed_tn

CMD ["python", "-m", "seed_tn.main"]
