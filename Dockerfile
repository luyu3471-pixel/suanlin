FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN mkdir -p /state /keys && chown 10001:10001 /state /keys
COPY suanlin/ suanlin/
COPY web/ web/
COPY results/simulation_summary.json results/
COPY examples/office.txt examples/
COPY tools/container_runtime.py tools/
USER 10001:10001
CMD ["python", "-m", "tools.container_runtime", "serve"]
