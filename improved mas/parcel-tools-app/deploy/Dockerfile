# The private website: build from the parcel-tools-app folder with
#   docker build -f deploy/Dockerfile -t parcel-tools .
FROM node:22-slim AS screens
WORKDIR /app
COPY package.json ./
# Electron itself is not needed to build the screens
RUN ELECTRON_SKIP_BINARY_DOWNLOAD=1 npm install --no-audit --no-fund
COPY index.html vite.config.js tailwind.config.js postcss.config.js ./
COPY src src
COPY public public
RUN npm run build:web
# A font with Arabic letters for exported PDFs
RUN npm install --no-save --no-audit --no-fund dejavu-fonts-ttf@2.37.3

FROM python:3.13-slim
WORKDIR /app
COPY backend/requirements.txt backend/requirements.txt
COPY deploy/requirements-web.txt deploy/requirements-web.txt
RUN pip install --no-cache-dir -r deploy/requirements-web.txt
COPY backend backend
COPY --from=screens /app/dist dist
COPY --from=screens /app/node_modules/dejavu-fonts-ttf/ttf/DejaVuSans.ttf /usr/share/fonts/truetype/dejavu/DejaVuSans.ttf
ENV PARCEL_TOOLS_WEB=1 PARCEL_TOOLS_DATA=/data PORT=8080
VOLUME /data
WORKDIR /app/backend
# One worker: sign-in limits and caches live in memory
CMD ["sh", "-c", "exec gunicorn -w 1 --threads 8 --timeout 180 -b 0.0.0.0:${PORT} app:app"]
