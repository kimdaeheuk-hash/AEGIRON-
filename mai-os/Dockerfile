FROM node:22-slim AS console
WORKDIR /console
COPY console/package.json console/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY console ./
RUN npx vite build

FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml ./
COPY maios ./maios
COPY adapters ./adapters
COPY sim ./sim
COPY scenarios ./scenarios
# editable install: the API finds scenarios/ and console/dist next to the package
RUN pip install --no-cache-dir -e .
COPY --from=console /console/dist ./console/dist
EXPOSE 8000
CMD ["uvicorn", "maios.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
