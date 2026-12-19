FROM python:3.12-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY elsys2mqtt.py .

ENV PYTHONUNBUFFERED=1
CMD ["python", "elsys2mqtt.py"]
