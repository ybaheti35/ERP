# SATYAM ERP — production image with LibreOffice for Excel→PDF PO generation
FROM python:3.13-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8083 \
    LIBREOFFICE_PATH=/usr/bin/soffice

WORKDIR /app

# LibreOffice + fonts (needed for faithful Calc → PDF print layout)
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      libreoffice-calc \
      libreoffice-writer \
      fonts-liberation \
      fonts-dejavu-core \
      fontconfig \
      ca-certificates \
 && apt-get clean \
 && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY backend /app/backend
COPY frontend /app/frontend

WORKDIR /app/backend

EXPOSE 8083

CMD ["python", "api_server.py"]
