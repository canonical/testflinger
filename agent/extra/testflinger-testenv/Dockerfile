ARG BASE_IMAGE=ubuntu:22.04

# Bring in the official Rust image as a reference stage.
FROM rust:1.99-slim AS rust-source

# Build stage: compile wheels for packages without prebuilt wheels on all
# supported architectures. Rust is copied in from rust-source and only used
# here, so the final image doesn't ship any toolchain.
FROM ${BASE_IMAGE} AS wheel-builder
ENV container=docker
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y \
    build-essential python3-dev python3-pip python3-venv \
    pkg-config libssl-dev && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /tmp/wheel-venv && /tmp/wheel-venv/bin/pip install --upgrade pip
ENV RUSTUP_HOME=/usr/local/rustup \
    CARGO_HOME=/usr/local/cargo \
    PATH=/usr/local/cargo/bin:$PATH
COPY --from=rust-source /usr/local/rustup /usr/local/rustup
COPY --from=rust-source /usr/local/cargo /usr/local/cargo
COPY requirements-wheels.txt /tmp/requirements-wheels.txt
RUN /tmp/wheel-venv/bin/pip wheel --wheel-dir /wheels -r /tmp/requirements-wheels.txt

FROM ${BASE_IMAGE}
ENV container=docker
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y \
    --no-install-recommends \
    ca-certificates curl gettext-base git jq lsb-release openssh-client \
    pipx python3-pip python3-requests python3-setuptools python3-venv \
    software-properties-common sudo sshpass wget \
    && rm -rf /var/lib/apt/lists/*
# System-wide uv: usable by `ubuntu` and via `sudo uv`
RUN PIPX_HOME=/opt/pipx PIPX_BIN_DIR=/usr/local/bin pipx install uv

RUN adduser -u 1000 --disabled-password ubuntu || /bin/true
RUN echo "ubuntu ALL=(root) NOPASSWD:ALL" > /etc/sudoers.d/ubuntu && \
    echo 'Defaults:ubuntu env_keep += "http_proxy https_proxy no_proxy HTTP_PROXY HTTPS_PROXY NO_PROXY UV_BREAK_SYSTEM_PACKAGES PIP_BREAK_SYSTEM_PACKAGES"' >> /etc/sudoers.d/ubuntu && \
    chmod 0440 /etc/sudoers.d/ubuntu
#Avoid sudo rlimit error
RUN echo "Set disable_coredump false" >> /etc/sudo.conf

# Prebuilt wheels so pip/uv don't need a build toolchain in this image.
# Only use the system Python so the wheel tags always match.
ENV PIP_FIND_LINKS=/wheels \
    UV_FIND_LINKS=/wheels \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON_PREFERENCE=only-system
COPY --from=wheel-builder /wheels /wheels

# Everything below this line is run as the ubuntu user
USER ubuntu
WORKDIR /home/ubuntu

# Install certification-lab-ci-tools via its installer using --skip-device.
# The installer stays in the home directory so it can be re-run later
ARG TOOLS_REF="v0.1.0"
ARG TOOLS_URL="https://raw.githubusercontent.com/canonical/certification-lab-ci-tools"
ENV TOOLS_PATH="/home/ubuntu/tools"
ADD --chown=ubuntu:ubuntu --chmod=0755 \
    ${TOOLS_URL}/${TOOLS_REF}/install_tools.sh /home/ubuntu/install_tools.sh
RUN bash install_tools.sh ${TOOLS_PATH} --branch ${TOOLS_REF} \
        --skip-device && \
    uv cache clean && \
    sudo rm -rf /var/lib/apt/lists/*
LABEL com.canonical.testflinger.tools-ref="${TOOLS_REF}"

# Add scriptlets and local bin to PATH for the ubuntu user
ENV PATH="${PATH}:${TOOLS_PATH}/scriptlets:${TOOLS_PATH}/scriptlets/sru-helpers:/home/ubuntu/.local/bin" \
    SCRIPTLETS_PATH="${TOOLS_PATH}/scriptlets" \
    TOOLS_PATH_DEVICE=".scriptlets"
# Allow `tf-test` to install packages in system
# TODO: evaluate if `pip` based installation should be deprecated in favor of only uv venv
ENV UV_BREAK_SYSTEM_PACKAGES=true \
    PIP_BREAK_SYSTEM_PACKAGES=true

CMD [ "/bin/bash" ]
