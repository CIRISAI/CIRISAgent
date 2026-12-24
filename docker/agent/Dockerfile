# Multi-stage build for optimized production image
# Stage 1: Build stage with compilation tools
FROM python:3.12-slim as builder

# Install build dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    python3-dev \
    && rm -rf /var/lib/apt/lists/*

# Set working directory
WORKDIR /app

# Copy requirements and install Python dependencies
COPY requirements.txt .
RUN pip install --user --no-cache-dir -r requirements.txt

# Stage 2: Runtime stage with minimal dependencies
FROM python:3.12-slim

# Install only runtime dependencies
# TPM2 TSS libraries required for CIRISVerify attestation:
#   - libtss2-esys: ESYS API (high-level TPM commands)
#   - libtss2-tcti-device: TCTI for talking to /dev/tpm0
#   - libtss2-tctildr: TCTI loader the FFI calls to discover/load TCTIs
#                      at runtime. Without this the attestation init fails
#                      with "Failed to load library: libtss2-tctildr.so.0"
#                      and Lens trace events arrive with null verify fields.
RUN apt-get update && apt-get install -y \
    curl \
    libtss2-esys-3.0.2-0t64 \
    libtss2-tcti-device0t64 \
    libtss2-tctildr0t64 \
    && rm -rf /var/lib/apt/lists/* \
    && python3 -c "import ctypes; ctypes.CDLL('libtss2-tctildr.so.0')"

# Create non-root user for security
RUN useradd -m -u 1000 ciris

# Set working directory
WORKDIR /app

# Copy Python packages from builder
COPY --from=builder /root/.local /home/ciris/.local

# Copy application code
COPY --chown=ciris:ciris . .

# Create necessary directories with proper permissions
# Note: .ciris_keys directory will be copied from repo if it exists
# identity/ too: a new volume takes the owner of the folder it is mounted on, and without the folder that is root, so the
# agent could not write its key and did not start.
RUN mkdir -p /app/data /app/logs /app/data_archive /app/identity && \
    chown -R ciris:ciris /app/data /app/logs /app/data_archive /app/identity && \
    chmod 750 /app/data /app/logs /app/data_archive /app/identity && \
    # Ensure /app directory itself is writable by ciris user for audit_logs.jsonl
    chown ciris:ciris /app && \
    chmod 755 /app

# Switch to non-root user
USER ciris

# Ensure Python packages are in PATH
ENV PATH=/home/ciris/.local/bin:$PATH

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD curl -f http://localhost:8080/v1/system/health || exit 1

# Default command
CMD ["python", "main.py"]
