#!/bin/bash
# Sets the WhatsApp bridge to start automatically in the background on login.
set -e
BRIDGE_DIR="$HOME/Projects/whatsapp-mcp/whatsapp-bridge"
LABEL="com.whatsapp-mcp.bridge"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"

echo "Building the bridge..."
cd "$BRIDGE_DIR"
go build -o whatsapp-bridge .

mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$BRIDGE_DIR/whatsapp-bridge</string></array>
  <key>WorkingDirectory</key><string>$BRIDGE_DIR</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>$BRIDGE_DIR/bridge.log</string>
  <key>StandardErrorPath</key><string>$BRIDGE_DIR/bridge.log</string>
</dict>
</plist>
PLISTEOF

launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
sleep 8
if launchctl print "gui/$(id -u)/$LABEL" | grep -q "state = running"; then
  echo ""
  echo "DONE: the bridge is running in the background and will start on every login."
else
  echo ""
  echo "PROBLEM: the bridge did not stay running. Last log lines:"
fi
tail -n 5 "$BRIDGE_DIR/bridge.log"
