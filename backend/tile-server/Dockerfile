FROM python:3.11-slim-bookworm

LABEL maintainer="cuDicom"
LABEL description="DICOM WSI + SVS Tile Server"

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    # Build tools
    build-essential \
    gcc \
    g++ \
    cmake \
    pkg-config \
    # GDCM for DICOM decode fallback
    libgdcm-dev \
    python3-gdcm \
    gdcm-tools \
    # libjpeg-turbo for fast JPEG baseline decode
    libjpeg62-turbo-dev \
    libjpeg-turbo-progs \
    # OpenJPEG for JPEG2000
    libopenjp2-7-dev \
    libopenjp2-tools \
    # OpenSlide C library — SVS/NDPI/MRXS fallback reader
    libopenslide-dev \
    openslide-tools \
    # PostgreSQL client libs
    libpq-dev \
    # Networking
    curl \
    # Cleanup
    && rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Copy requirements first for layer caching
COPY requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY app/ ./app/

# Create data directory for DICOM files
RUN mkdir -p /data/dicom

# Expose port
EXPOSE 8000

# Health check
HEALTHCHECK --interval=10s --timeout=5s --start-period=30s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Run the application
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "4", "--loop", "uvloop"]