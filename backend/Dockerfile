# liboqs has no wheel, so it is built from source. Kept in a separate stage so
# the runtime image carries the compiled library without the build toolchain.
FROM python:3.12-slim AS liboqs-build

# libssl-dev: liboqs uses OpenSSL for its symmetric primitives and its CMake
# configure step fails ("Could NOT find OpenSSL") without the headers. The
# runtime image needs no extra package — python:3.12-slim already ships libssl3.
RUN apt-get update && apt-get install -y --no-install-recommends \
        build-essential cmake ninja-build git ca-certificates libssl-dev pkg-config \
    && rm -rf /var/lib/apt/lists/*

# Only the two standardized mechanisms used by crypto_service.py are needed.
# Avoid compiling every experimental algorithm on each demonstration laptop.
ARG LIBOQS_VERSION=0.16.0
RUN git clone --branch ${LIBOQS_VERSION} --depth 1 \
        https://github.com/open-quantum-safe/liboqs.git /tmp/liboqs \
 && cmake -GNinja -S /tmp/liboqs -B /tmp/liboqs/build \
        -DBUILD_SHARED_LIBS=ON \
        -DCMAKE_INSTALL_PREFIX=/usr/local \
        -DOPENSSL_ROOT_DIR=/usr \
        -DOQS_BUILD_ONLY_LIB=ON \
        '-DOQS_MINIMAL_BUILD=KEM_ml_kem_768;SIG_ml_dsa_65' \
 && cmake --build /tmp/liboqs/build --parallel \
 && cmake --install /tmp/liboqs/build \
 && rm -rf /tmp/liboqs


FROM python:3.12-slim

COPY --from=liboqs-build /usr/local/lib/liboqs* /usr/local/lib/
COPY --from=liboqs-build /usr/local/include/oqs /usr/local/include/oqs
RUN ldconfig

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# A hosted chain must have the same contract ABI as the one we deploy. The
# backend-only build context cannot see contracts/out from the repository root.
RUN python -c "from app.chain_client import load_contract_artifact; a = load_contract_artifact(); assert a['abi'] and a['bytecode']['object'].startswith('0x')"

# Fail fast if the post-quantum mechanisms are unavailable. A container that
# starts without them would silently lose every signature guarantee, which is
# the exact failure this project was built to eliminate.
RUN python -c "\
from app.crypto_service import pqc_available, ML_KEM_ALG, ML_DSA_ALG; \
assert pqc_available(), 'liboqs missing %s / %s' % (ML_KEM_ALG, ML_DSA_ALG); \
print('PQC available:', ML_KEM_ALG, ML_DSA_ALG)"

EXPOSE 8000
CMD ["sh", "-c", "if [ -n \"$MONGODB_URI\" ]; then python seed_admin.py || exit 1; fi; exec uvicorn app.main:app --host 0.0.0.0 --port \"${PORT:-8000}\""]
