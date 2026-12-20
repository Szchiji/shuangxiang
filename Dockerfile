FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

RUN mkdir -p /data

# asyncio.run 在 Python 3.11 下将 SIGINT 转为主任务取消，执行 finally 清理。
STOPSIGNAL SIGINT

CMD ["python", "main.py"]
