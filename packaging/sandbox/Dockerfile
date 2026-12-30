FROM debian:bookworm AS engine
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git make g++
RUN git clone --filter=blob:none --no-checkout https://github.com/PonomarevRA/code-tree.git /engine \
    && git -C /engine checkout --detach 4a69f49b33c3fb80a8d3aa70556f2aa326f99dc0 \
    && make -C /engine -j2 all api

FROM python:3.13-bookworm
COPY --from=engine /engine/out/native/code-tree /engine/out/native/libcodetree.so /opt/code-tree/
ENV ATLAS_CODE_TREE_BIN=/opt/code-tree/code-tree ATLAS_CODE_TREE_LIB=/opt/code-tree/libcodetree.so
WORKDIR /opt/atlas
COPY requirements.lock /opt/atlas/
RUN python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: \
    -c requirements.lock tree-sitter tree-sitter-sql tree-sitter-python tree-sitter-c-sharp tree-sitter-java tree-sitter-javascript tree-sitter-typescript tree-sitter-go tree-sitter-cpp pyyaml ijson psutil defusedxml \
    fastapi uvicorn httpx mcp pygments html5lib tinycss2 cssselect2 gherkin-official
RUN python -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: \
    -c requirements.lock graphistry igraph pandas
COPY atlas/ ./atlas/
COPY mods/ ./mods/
COPY resources/parser-views/ ./resources/parser-views/
COPY resources/code-health/ ./resources/code-health/
COPY resources/code-patterns/ ./resources/code-patterns/
ENV HOME=/tmp/user PYTHONDONTWRITEBYTECODE=1 PYTHONNOUSERSITE=1
USER 65534:65534
ENTRYPOINT ["/usr/local/bin/python", "-B", "-m", "atlas.sandbox_worker"]
