# Pipeline image. Ollama is not inside: the container talks to Ollama on the
# host (see docker-compose.yml), so the model runs natively.
FROM python:3.11-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8

# CPU-only torch first, otherwise pip pulls the multi-GB CUDA build
RUN pip install --no-cache-dir torch==2.15.0 --index-url https://download.pytorch.org/whl/cpu

COPY requirements.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements.txt \
 && pip install --no-cache-dir detoxify==0.5.4 --no-deps

COPY src ./src
COPY configs ./configs
COPY data ./data
COPY scripts ./scripts
COPY tests ./tests
RUN pip install --no-cache-dir --no-deps -e .

CMD ["python", "-m", "shlp.run_pipeline", "--experiment", "configs/experiment_smoke.yaml"]
