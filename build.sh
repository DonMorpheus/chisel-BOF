#!/usr/bin/env bash
# Reproducible build of chisel-bof (ctrgrb/chisel-bof) as a Maelstrom Coffee COFF .o (x64).
# Needs only mingw-w64 x86_64 + python3 + curl; fetches pinned Mbed TLS 3.6.7 tarball (sha256 verified).
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BOF_DIR="$HERE/src"
MBED_VER=3.6.7
MBED_SHA256=7312b70b067b6a271961c8d36c3b8f9ba3e86fe6b26f18af13cd70430ee52ed1
CACHE="$HERE/deps/cache"
TARBALL="$CACHE/mbedtls-$MBED_VER.tar.gz"
WORK="$HERE/build"
MBED_SRC="$WORK/mbedtls-$MBED_VER"

mkdir -p "$CACHE" "$WORK"
if [ ! -f "$TARBALL" ]; then
  curl -fL --retry 3 -sS -o "$TARBALL.tmp" "https://github.com/Mbed-TLS/mbedtls/archive/refs/tags/v$MBED_VER.tar.gz"
  mv "$TARBALL.tmp" "$TARBALL"
fi
echo "$MBED_SHA256  $TARBALL" | sha256sum -c -

rm -rf "$MBED_SRC" "$WORK/mbed" "$WORK/out"
tar -xzf "$TARBALL" -C "$WORK"
mkdir -p "$WORK/mbed" "$WORK/out"

CC=x86_64-w64-mingw32-gcc
LD=x86_64-w64-mingw32-ld
FLAGS="-O2 -std=c11 -fpic -fno-stack-protector -U_FORTIFY_SOURCE -fno-tree-loop-distribute-patterns -mno-stack-arg-probe -fno-ident"
STRICT="-Werror=implicit-function-declaration -Werror=implicit-int -Werror=int-conversion -Werror=incompatible-pointer-types -Werror=discarded-qualifiers"
INC=(-I "$HERE/include-mbed" -I "$MBED_SRC/include")

for f in "$MBED_SRC"/library/*.c; do
  b="$(basename "$f" .c)"
  [ "$b" = "platform" ] && continue
  $CC -c $FLAGS $STRICT "${INC[@]}" -o "$WORK/mbed/$b.o" "$f"
done
$CC -c $FLAGS $STRICT -o "$WORK/mbed/mbedfmt.o" "$BOF_DIR/mbedfmt.c"
$CC -c $FLAGS $STRICT -DCOFFEE_BOF -DPE_MAIN -I "$BOF_DIR" "${INC[@]}" -o "$WORK/out/stock.o" "$BOF_DIR/stock_coffee.c"
$CC -c $FLAGS $STRICT -I "$BOF_DIR" -o "$WORK/out/crypto.o" "$BOF_DIR/crypto.c"
$CC -c $FLAGS $STRICT -I "$BOF_DIR" -o "$WORK/out/x25519.o" "$BOF_DIR/x25519.c"

LIBGCC="$($CC -print-libgcc-file-name)"
$LD -r -nostdlib -o "$WORK/merged.o" "$WORK/out/stock.o" "$WORK/out/crypto.o" "$WORK/out/x25519.o" "$WORK/mbed/"*.o "$LIBGCC"
python3 "$HERE/tools/map_and_audit.py" "$WORK/merged.o" "$WORK/bssfixed.o" "$WORK/mapped.o" "$HERE/ObjectFiles/chisel-bof.coffee.x64.o"
