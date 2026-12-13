FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 1000 publisher && useradd -u 1000 -g 1000 -M publisher \
    && mkdir /state && chown 1000:1000 /state
WORKDIR /app
COPY profile_core.py publisher.py observer.py ./
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 1000:1000
CMD ["python", "/app/publisher.py"]
