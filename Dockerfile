FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends libopus0 libspeexdsp1 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir aiohttp==3.* opuslib==3.0.1 numpy pyyaml
WORKDIR /app
COPY bridge.py aec.py /app/
CMD ["python", "-u", "/app/bridge.py"]
