#!/usr/bin/env bash
# Remove what the API Worker never loads from its installed packages: slim-api-packages.sh <build folder>
# A Worker keeps every compiled library in its 128 MB of memory, whether it is imported or not.
# worker/node_crypto.py stands in for cryptography and OpenSSL.
set -euo pipefail
cd "$1/python_modules"
rm -rf cryptography cryptography-*.dist-info OpenSSL pyopenssl-*.dist-info \
  cffi cffi-*.dist-info pycparser pycparser-*.dist-info _cffi_backend.*.so
# Pillow only opens PNG, JPEG and WebP here.
rm -f PIL/_imagingft.*.so PIL/_imagingmath.*.so PIL/_imagingmorph.*.so PIL/_imagingtk.*.so \
  PIL/_imagingcms.*.so PIL/_avif.*.so
echo "Compiled libraries left:"
find . -name '*.so' | sort
