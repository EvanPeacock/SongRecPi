# Cross-build songrec for the Pi (Raspberry Pi OS 11 Bullseye, 32-bit armhf, glibc 2.31)
# from an ARM Mac: a native arm64 Bullseye container with the armhf cross-compiler and
# Bullseye's armhf libraries (glib for the host too: songrec's build script uses it), so the binary links against exactly what the Pi has.
FROM debian:bullseye
# Bullseye is retired from the main mirrors: use Debian's archive.
RUN printf 'deb http://archive.debian.org/debian bullseye main\ndeb http://archive.debian.org/debian-security bullseye-security main\n' > /etc/apt/sources.list \
    && rm -f /etc/apt/sources.list.d/*
RUN dpkg --add-architecture armhf && apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl build-essential pkg-config cmake clang libclang-dev perl git \
        gcc-arm-linux-gnueabihf g++-arm-linux-gnueabihf libc6-dev-armhf-cross \
        libasound2-dev:armhf libglib2.0-dev:armhf libssl-dev:armhf \
        libglib2.0-dev libglib2.0-dev-bin \
    && rm -rf /var/lib/apt/lists/*
RUN curl -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal \
        --target armv7-unknown-linux-gnueabihf
ENV PATH=/root/.cargo/bin:$PATH \
    CARGO_TARGET_ARMV7_UNKNOWN_LINUX_GNUEABIHF_LINKER=arm-linux-gnueabihf-gcc \
    CC_armv7_unknown_linux_gnueabihf=arm-linux-gnueabihf-gcc \
    CXX_armv7_unknown_linux_gnueabihf=arm-linux-gnueabihf-g++ \
    AR_armv7_unknown_linux_gnueabihf=arm-linux-gnueabihf-ar \
    PKG_CONFIG_ALLOW_CROSS=1 \
    PKG_CONFIG_LIBDIR_armv7_unknown_linux_gnueabihf=/usr/lib/arm-linux-gnueabihf/pkgconfig:/usr/share/pkgconfig \
    BINDGEN_EXTRA_CLANG_ARGS_armv7_unknown_linux_gnueabihf="--sysroot=/usr/arm-linux-gnueabihf -I/usr/include"
WORKDIR /src
