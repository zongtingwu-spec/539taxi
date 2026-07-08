FROM python:3.13-slim

WORKDIR /app

# 先裝相依（利用 layer 快取）
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 複製程式
COPY . .

# 資料庫放在持久磁碟（fly volume 掛在 /data）
ENV TAXI_DB=/data/taxi.db

EXPOSE 8080
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]
