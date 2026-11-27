#!/bin/bash
set -euo pipefail
umask 077
root="$(mktemp -d "${TMPDIR:-/tmp}/crm-pg-toolchain.XXXXXX")"
printf 'private toolchain: %s\n' "$root"
cd "$root"
curl -fsSL --proto '=https' --max-time 90 -o postgresql-17.12.tar.bz2 https://ftp.postgresql.org/pub/source/v17.12/postgresql-17.12.tar.bz2
printf '%s  %s\n' 9cf136a703d8ee2f83465c43be4e9e8e7930c82b0bfba13be7e2537be769ac55 postgresql-17.12.tar.bz2 | shasum -a 256 -c -
tar -xjf postgresql-17.12.tar.bz2
cd postgresql-17.12
./configure --prefix="$root/install" --without-icu --without-readline --without-zlib > "$root/configure.log" 2>&1 || { tail -25 "$root/configure.log"; exit 1; }
echo "configure complete"
make -j2 > "$root/build.log" 2>&1 || { tail -30 "$root/build.log"; exit 1; }
make install > "$root/install.log" 2>&1 || { tail -20 "$root/install.log"; exit 1; }
"$root/install/bin/postgres" --version
printf 'completed toolchain: %s\n' "$root/install/bin"
