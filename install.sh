#!/usr/bin/env bash
# Install CamDroid for the current user: check system tools, build the Python venv,
# add a launcher entry with real paths, and optionally set up the virtual camera.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
APPS="$HOME/.local/share/applications"
ICON_DIR="$HOME/.local/share/icons/hicolor/512x512/apps"

. /etc/os-release 2>/dev/null || true
FAMILY="${ID_LIKE:-} ${ID:-}"

pkg_hint() {
    # $1 = missing command; prints the package to install on this distro family
    local cmd="$1"
    case "$FAMILY" in
        *fedora*|*rhel*|*bazzite*)
            case "$cmd" in
                ffmpeg) echo "ffmpeg (RPM Fusion)" ;;
                v4l2-ctl) echo "v4l-utils" ;;
                adb) echo "android-tools" ;;
                pactl) echo "pulseaudio-utils" ;;
                v4l2loopback) echo "akmod-v4l2loopback (RPM Fusion)" ;;
                gst-launch-1.0) echo "gstreamer1-tools gstreamer1-plugin-pipewire" ;;
                *) echo "$cmd" ;;
            esac ;;
        *debian*|*ubuntu*)
            case "$cmd" in
                python3) echo "python3 python3-venv" ;;
                v4l2-ctl) echo "v4l-utils" ;;
                adb) echo "adb" ;;
                pactl) echo "pulseaudio-utils" ;;
                v4l2loopback) echo "v4l2loopback-dkms v4l2loopback-utils" ;;
                gst-launch-1.0) echo "gstreamer1.0-tools gstreamer1.0-pipewire" ;;
                *) echo "$cmd" ;;
            esac ;;
        *arch*)
            case "$cmd" in
                python3) echo "python" ;;
                v4l2-ctl) echo "v4l-utils" ;;
                adb) echo "android-tools" ;;
                pactl) echo "libpulse" ;;
                v4l2loopback) echo "v4l2loopback-dkms" ;;
                gst-launch-1.0) echo "gstreamer gst-plugin-pipewire" ;;
                *) echo "$cmd" ;;
            esac ;;
        *)
            case "$cmd" in
                v4l2-ctl) echo "v4l-utils" ;;
                adb) echo "adb (Android platform-tools)" ;;
                pactl) echo "pulseaudio-utils" ;;
                *) echo "$cmd" ;;
            esac ;;
    esac
}

missing_required=()
for cmd in python3 ffmpeg v4l2-ctl openssl; do
    command -v "$cmd" >/dev/null 2>&1 || missing_required+=("$cmd")
done
if [ "${#missing_required[@]}" -gt 0 ]; then
    echo "Missing required tools:"
    for cmd in "${missing_required[@]}"; do
        echo "  $cmd  ->  install: $(pkg_hint "$cmd")"
    done
    echo "Install them and run this script again."
    exit 1
fi

py_ok=$(python3 -c 'import sys; print(int(sys.version_info >= (3, 10)))')
if [ "$py_ok" != "1" ]; then
    echo "Python 3.10 or newer is required (found $(python3 --version))."
    exit 1
fi

echo "Optional tools (needed only for USB phones, the phone mic, and the Desktop source):"
for cmd in adb pactl; do
    command -v "$cmd" >/dev/null 2>&1 || echo "  missing $cmd  ->  install: $(pkg_hint "$cmd")"
done
if ! command -v gst-launch-1.0 >/dev/null 2>&1 || ! /usr/bin/python3 -c 'import gi' >/dev/null 2>&1; then
    echo "  Desktop source on Wayland also needs gst-launch-1.0, the PipeWire plugin,"
    echo "  python3-gobject (system Python), and xdg-desktop-portal with ScreenCast."
fi

echo "Creating the Python environment..."
python3 -m venv "$HERE/.venv"
"$HERE/.venv/bin/pip" install --quiet -r "$HERE/requirements.txt"

echo "Adding the launcher entry..."
mkdir -p "$APPS" "$ICON_DIR"
if command -v magick >/dev/null 2>&1; then
    magick "$HERE/icons/camdroid.png" -resize 512x512 "$ICON_DIR/camdroid.png"
else
    cp "$HERE/icons/camdroid.png" "$ICON_DIR/camdroid.png"
fi
cat > "$APPS/camdroid.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=CamDroid
Comment=Use your phone as a webcam
Exec=$HERE/.venv/bin/python $HERE/phonecam.py
TryExec=$HERE/.venv/bin/python
Path=$HERE
Icon=camdroid
Terminal=false
Categories=AudioVideo;Video;
Keywords=webcam;camera;phone;
EOF
# An older launcher entry for this app points at the same script; replace it.
old="$APPS/phonecam.desktop"
if [ -f "$old" ] && grep -q "phonecam.py" "$old"; then
    rm "$old"
fi
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APPS" || true

echo "Checking the virtual camera..."
has_camdroid_cam() {
    for name in /sys/class/video4linux/video*/name; do
        [ -e "$name" ] && [ "$(cat "$name")" = "CamDroid" ] && return 0
    done
    return 1
}
if has_camdroid_cam; then
    echo "  CamDroid virtual camera is ready."
elif ! modinfo v4l2loopback >/dev/null 2>&1; then
    echo "  v4l2loopback is not installed  ->  install: $(pkg_hint v4l2loopback)"
    echo "  Then run this script again to finish the virtual camera setup."
else
    echo "  The virtual camera needs one-time root setup (it creates a camera called CamDroid)."
    read -r -p "  Set it up now with sudo? [y/N] " answer || answer=""
    if [ "${answer:-N}" = "y" ] || [ "${answer:-N}" = "Y" ]; then
        sudo tee /etc/modprobe.d/camdroid-v4l2loopback.conf >/dev/null <<'EOF'
options v4l2loopback devices=1 exclusive_caps=1 card_label=CamDroid
EOF
        sudo tee /etc/modules-load.d/camdroid-v4l2loopback.conf >/dev/null <<'EOF'
v4l2loopback
EOF
        sudo modprobe v4l2loopback || true
        if has_camdroid_cam; then
            echo "  CamDroid virtual camera is ready."
        else
            echo "  The module loaded, but no CamDroid device yet. Reboot, then open CamDroid."
        fi
    else
        echo "  Skipped. Run this script again to set it up later."
    fi
fi

echo
echo "Done. Open CamDroid from your application menu, or run:"
echo "  $HERE/.venv/bin/python $HERE/phonecam.py"
