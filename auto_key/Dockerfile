FROM python:3.13-alpine3.22
RUN pip install --no-cache-dir paho-mqtt==2.1.0
COPY rootfs/ /
ENV PYTHONUNBUFFERED=1
CMD ["python3", "/app/main.py"]
