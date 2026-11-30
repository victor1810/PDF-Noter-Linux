#!/usr/bin/env bash
# Build a Debian/Ubuntu .deb package from the source checkout.
# Requires: dpkg-deb (from dpkg-dev), python3-venv, network access for pip.
set -euo pipefail
cd "$(dirname "$0")"

VERSION="0.6.0"
ARCH="$(dpkg --print-architecture)"
DIST_DIR="build/linux"
WORK_DIR="build/pyinstaller"
PKG_ROOT="build/deb/pdf-noter"
DEB_FILE="dist/pdf-noter_${VERSION}_${ARCH}.deb"

if ! command -v dpkg-deb >/dev/null 2>&1; then
    echo "dpkg-deb not found. Install it: sudo apt install dpkg-dev" >&2
    exit 1
fi

echo "==> Preparing build environment"
if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
fi
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt pyinstaller

echo "==> Building PDF Noter with PyInstaller"
rm -rf "$WORK_DIR" "$PKG_ROOT"
mkdir -p "$DIST_DIR" dist
.venv/bin/python -m PyInstaller \
    --noconfirm --clean \
    --distpath "$DIST_DIR" \
    --workpath "$WORK_DIR" \
    "PDF-Noter-Linux.spec"

if [ ! -x "$DIST_DIR/PDF-Noter/pdf-noter" ]; then
    echo "PyInstaller did not produce $DIST_DIR/PDF-Noter/pdf-noter" >&2
    exit 1
fi

echo "==> Assembling package tree"
mkdir -p \
    "$PKG_ROOT/DEBIAN" \
    "$PKG_ROOT/opt/pdf-noter" \
    "$PKG_ROOT/usr/bin" \
    "$PKG_ROOT/usr/share/applications" \
    "$PKG_ROOT/usr/share/icons/hicolor/256x256/apps"
cp -a "$DIST_DIR/PDF-Noter/." "$PKG_ROOT/opt/pdf-noter/"

cat > "$PKG_ROOT/DEBIAN/control" <<EOF
Package: pdf-noter
Version: $VERSION
Section: utils
Priority: optional
Architecture: $ARCH
Maintainer: victor1810 <victor1810@users.noreply.github.com>
Depends: libc6, libstdc++6, libxcb1, libxcb-cursor0, libxkbcommon-x11-0, libgl1, libegl1, libdbus-1-3, libfontconfig1, libxrender1, libxcb-shape0, libxcb-randr0, libxcb-image0, libxcb-keysyms1, libxcb-xinerama0
Recommends: tesseract-ocr, tesseract-ocr-rus, sane-utils
Description: Independent PDF viewer with annotations, OCR and scanning
 PDF Noter is a free, independent PDF viewer for Debian/Ubuntu. It supports
 continuous scrolling, several documents in tabs, annotations, page tools,
 SANE scanners and Tesseract OCR. It is not affiliated with PDF-XChange.
EOF

cat > "$PKG_ROOT/usr/bin/pdf-noter" <<'EOF'
#!/bin/sh
exec /opt/pdf-noter/pdf-noter "$@"
EOF

cat > "$PKG_ROOT/usr/share/applications/pdf-noter.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Version=1.0
Name=PDF Noter
GenericName=PDF Viewer
Comment=Independent PDF viewer with annotations and OCR
Exec=/usr/bin/pdf-noter %F
Icon=pdf-noter
Terminal=false
Categories=Office;Viewer;Graphics;
MimeType=application/pdf;image/png;image/jpeg;image/tiff;image/bmp;image/gif;image/webp;
StartupNotify=true
EOF

cp resources/app.png \
    "$PKG_ROOT/usr/share/icons/hicolor/256x256/apps/pdf-noter.png"

chmod 755 "$PKG_ROOT/usr/bin/pdf-noter"
chmod 644 \
    "$PKG_ROOT/DEBIAN/control" \
    "$PKG_ROOT/usr/share/applications/pdf-noter.desktop" \
    "$PKG_ROOT/usr/share/icons/hicolor/256x256/apps/pdf-noter.png"

echo "==> Building $DEB_FILE"
if command -v fakeroot >/dev/null 2>&1; then
    fakeroot dpkg-deb --build "$PKG_ROOT" "$DEB_FILE"
else
    dpkg-deb --build --root-owner-group "$PKG_ROOT" "$DEB_FILE"
fi

echo
echo "Done: $DEB_FILE"
echo "Install with: sudo apt install ./$DEB_FILE"
echo "OCR needs:    sudo apt install tesseract-ocr tesseract-ocr-rus"
echo "Scanning:     sudo apt install sane-utils"
