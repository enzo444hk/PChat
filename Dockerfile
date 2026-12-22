FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1
WORKDIR /app

COPY requirements.txt .
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && dpkg-query -W -f='${Status}' libatomic1 | grep -q 'install ok installed' \
    && pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium

COPY alert_bot.py bot.py classifier.py common.py negotiator.py notifier.py ./

CMD ["python", "bot.py"]
