FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY gateway ./gateway
COPY config ./config
ENV GATEWAY_CONFIG=config/gateway.yaml
EXPOSE 8080
USER nobody
CMD ["uvicorn", "--factory", "gateway.app:create_app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
