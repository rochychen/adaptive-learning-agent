FROM public.ecr.aws/docker/library/python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN --mount=type=cache,id=adaptive-learning-agent-pip,target=/root/.cache/pip,sharing=locked \
    for attempt in 1 2 3; do \
        python -m pip install --disable-pip-version-check --timeout 90 --retries 5 -r requirements.txt && exit 0; \
        status=$?; \
        if [ "$attempt" -lt 3 ]; then \
            echo "pip install failed (attempt $attempt of 3); retrying in 3 seconds."; \
            sleep 3; \
        fi; \
    done; \
    exit "$status"
COPY app/ app/
COPY migrations/ migrations/
