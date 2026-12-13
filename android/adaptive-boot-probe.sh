#!/system/bin/sh
# H700 Adaptive Boot (RG28XX only) -- Tier A hardware fingerprint probe.
# Collects only facts readable even with a wrong panel configuration
# (this runs headless; it never touches the display) and writes them as
# JSON for tools/adaptive_boot.py's matcher, whose job is to CONFIRM the
# board is an RG28XX before anything is applied or locked. A board that
# does not confirm gets no writes.
# Output: /data/local/tmp/adaptive-boot-probe.json (and stdout)
set -u
out=/data/local/tmp/adaptive-boot-probe.json
tmp="${out}.tmp"

json_escape() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }
str_or_null() { if [ -n "$1" ]; then printf '"%s"' "$(json_escape "$1")"; else printf 'null'; fi; }
bool_or_null() { case "$1" in true|false) printf '%s' "$1" ;; *) printf 'null' ;; esac; }
num_or_null() { case "$1" in ''|*[!0-9]*) printf 'null' ;; *) printf '%s' "$1" ;; esac; }

# SoC: device-tree compatible is authoritative; fall back to properties.
soc=""
if [ -r /proc/device-tree/compatible ]; then
    soc="$(tr '\0' '\n' < /proc/device-tree/compatible 2>/dev/null | grep -m1 'sun50iw9\|sun50i' || true)"
    case "$soc" in *sun50iw9*) soc="sun50iw9p1" ;; esac
fi
[ -n "$soc" ] || soc="$(getprop ro.board.platform 2>/dev/null || true)"
[ -n "$soc" ] || soc="$(getprop ro.hardware 2>/dev/null || true)"

# PMIC chip id: the power-supply / pek device names name the AXP chip on
# this platform (e.g. axp2202-pek in EventHub logs).
pmic=""
for name_path in /sys/class/power_supply/*/uevent /proc/bus/input/devices; do
    [ -r "$name_path" ] || continue
    found="$(grep -oi 'axp[0-9]*' "$name_path" 2>/dev/null | head -1 | tr 'a-z' 'A-Z' || true)"
    if [ -n "$found" ]; then pmic="$found"; break; fi
done

# RAM: MemTotal rounded down to the nearest 256 MiB step.
ram_mib=""
kb="$(awk '/^MemTotal:/ {print $2; exit}' /proc/meminfo 2>/dev/null || true)"
case "$kb" in ''|*[!0-9]*) ;; *) ram_mib=$(( (kb / 1024 / 256) * 256 )) ;; esac

# Wi-Fi: an SDIO device or a wlan interface means a wireless chip exists.
wifi_present=""; wifi_sdio=""
if [ -e /sys/class/net/wlan0 ] || ls /sys/bus/sdio/devices/*/uevent >/dev/null 2>&1; then
    wifi_present=true
    wifi_sdio="$(grep -h 'SDIO_ID' /sys/bus/sdio/devices/*/uevent 2>/dev/null | head -1 || true)"
else
    # No wlan and no SDIO devices at all is positive evidence of absence.
    wifi_present=false
fi

# Sticks: a joystick device or ABS X/Y axes on the gamepad means sticks.
sticks_present=false
if [ -e /dev/input/js0 ]; then sticks_present=true; fi
if grep -A2 'gpio_keys' /proc/bus/input/devices 2>/dev/null | grep -q 'ABS='; then
    sticks_present=true
fi

# Panel: framebuffer virtual size (kernel-reported, display-independent).
panel_width=""; panel_height=""
if [ -r /sys/class/graphics/fb0/virtual_size ]; then
    IFS=, read -r panel_width panel_height < /sys/class/graphics/fb0/virtual_size || true
fi

{
    printf '{\n'
    printf '  "soc": %s,\n'            "$(str_or_null "$soc")"
    printf '  "pmic_chip_id": %s,\n'   "$(str_or_null "$pmic")"
    printf '  "ram_mib": %s,\n'        "$(num_or_null "$ram_mib")"
    printf '  "wifi_present": %s,\n'   "$(bool_or_null "$wifi_present")"
    printf '  "wifi_sdio_id": %s,\n'   "$(str_or_null "$wifi_sdio")"
    printf '  "sticks_present": %s,\n' "$(bool_or_null "$sticks_present")"
    printf '  "panel_width": %s,\n'    "$(num_or_null "$panel_width")"
    printf '  "panel_height": %s\n'    "$(num_or_null "$panel_height")"
    printf '}\n'
} > "$tmp" && mv "$tmp" "$out"
cat "$out"
log -t ADAPTIVE_BOOT "probe written to $out" 2>/dev/null || true
exit 0
