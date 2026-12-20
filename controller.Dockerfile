ARG PYTHON_BASE_IMAGE=python:3.12-slim
FROM ${PYTHON_BASE_IMAGE}

WORKDIR /app
COPY requirements.txt ./requirements.txt
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN pip install --no-cache-dir -r requirements.txt
COPY controller.py node_agent.py install-node.sh scheduling.py card_codes.py payment_gateway.py migrate_single_node.py migrate_plaintext_cards.py ./
COPY console_ui.py console.css ./
COPY .dockerignore ./
COPY controller.Dockerfile ./
COPY tests ./tests
RUN mkdir -p /data

ENV PYTHONDONTWRITEBYTECODE=1
CMD ["python", "/app/controller.py"]
