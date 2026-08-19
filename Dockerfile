FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    DATA_DIR=/data \
    PORT=23744

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

VOLUME /data

# DLNA/SSDP 需要 host 网络，端口在 compose 中无需映射
EXPOSE 23744

CMD ["python", "-m", "app.main"]
