FROM python:3.13-bookworm
WORKDIR /opt/atlas
COPY requirements.lock /opt/atlas/
RUN python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: \
    -c requirements.lock graphifyy tree-sitter-sql pyyaml ijson psutil defusedxml \
    fastapi uvicorn httpx mcp pygments html5lib tinycss2 cssselect2 gherkin-official
RUN python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: \
    -c requirements.lock graphistry igraph pandas
COPY atlas/ ./atlas/
COPY mods/ ./mods/
COPY resources/integrations/graphify/ ./resources/integrations/graphify/
COPY resources/code-health/ ./resources/code-health/
COPY resources/code-patterns/ ./resources/code-patterns/
ENV HOME=/tmp/user PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1
USER 65534:65534
ENTRYPOINT ["/usr/local/bin/python", "-B", "-m", "atlas.sandbox_worker"]
