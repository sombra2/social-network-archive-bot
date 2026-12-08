FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml bot.py accounts.txt.example ./
RUN cp accounts.txt.example accounts.txt
COPY src/ ./src/
COPY data/ ./data/

CMD ["python", "bot.py", "run"]
