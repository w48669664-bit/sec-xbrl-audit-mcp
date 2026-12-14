ARG BASE_IMAGE=apify/actor-python:3.12
FROM ${BASE_IMAGE}

WORKDIR /usr/src/app
RUN rm -rf /usr/src/app/* /usr/src/app/.actor /usr/src/app/.dockerignore /usr/src/app/.gitignore

# Copy dependency list first for Docker layer caching
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy Actor source code
COPY . ./

# Compile bytecode to verify syntax at build time
RUN python3 -m compileall -q src tests

# Default entrypoint supports both Standby MCP Server mode and standard batch Actor runs
CMD ["python3", "-m", "src"]
