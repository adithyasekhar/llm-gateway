# One image for every target: docker compose, any container platform, and AWS Lambda. On Lambda the Web Adapter
# extension translates invocations into HTTP requests to uvicorn; everywhere else it is inert.
FROM public.ecr.aws/awsguru/aws-lambda-adapter:1.1.0 AS lambda-adapter

FROM python:3.12-slim
COPY --from=lambda-adapter /lambda-adapter /opt/extensions/lambda-adapter
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY gateway ./gateway
COPY config ./config
ENV GATEWAY_CONFIG=config/gateway.yaml \
    PYTHONUNBUFFERED=1
EXPOSE 8080
USER nobody
CMD ["uvicorn", "--factory", "gateway.app:create_app", "--host", "0.0.0.0", "--port", "8080", "--workers", "1"]
