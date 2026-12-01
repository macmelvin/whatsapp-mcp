#!/bin/bash
# Links a SECOND WhatsApp number to Nova (read-only) on this Mac.
set -e
BASE="$HOME/Projects/whatsapp-mcp"
BRIDGE_DIR="$BASE/whatsapp-bridge-2"
LABEL="com.whatsapp-mcp.bridge2"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
CFG="$HOME/Library/Application Support/Claude/claude_desktop_config.json"

echo "1/4 Building the second bridge..."
cd "$BRIDGE_DIR"
go build -o whatsapp-bridge .

if [ ! -s store/whatsapp.db ] || ! grep -q "Successfully connected" pair.log 2>/dev/null; then
  echo ""
  read -r -p "2/4 Phone number of the SECOND WhatsApp, with country code (e.g. 6591234567): " PHONE
  PHONE="${PHONE//[^0-9]/}"
  rm -f pair-code.txt
  WA_PAIR_PHONE="$PHONE" WA_PORT=8081 ./whatsapp-bridge > pair.log 2>&1 &
  PID=$!
  echo "   Asking WhatsApp for a pairing code..."
  for i in $(seq 1 60); do [ -s pair-code.txt ] && break; sleep 1; done
  if [ ! -s pair-code.txt ]; then echo "No pairing code came back. Last log lines:"; tail -15 pair.log; kill $PID 2>/dev/null; exit 1; fi
  echo ""
  echo "   >>> PAIRING CODE:  $(cat pair-code.txt)  <<<"
  echo "   On the SECOND phone: WhatsApp > Settings > Linked devices > Link a device"
  echo "   > 'Link with phone number instead', then type the code above."
  echo "   Waiting up to 10 minutes..."
  for i in $(seq 1 600); do grep -q "Successfully connected" pair.log && break; kill -0 $PID 2>/dev/null || break; sleep 1; done
  if ! grep -q "Successfully connected" pair.log; then echo "Not linked yet. Last log lines:"; tail -15 pair.log; kill $PID 2>/dev/null; exit 1; fi
  echo "   Linked! Letting it download recent chats for 30 seconds..."
  sleep 30
  kill $PID 2>/dev/null || true
  sleep 2
fi

echo "3/4 Starting it in the background (and on every login)..."
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array><string>$BRIDGE_DIR/whatsapp-bridge</string></array>
  <key>EnvironmentVariables</key><dict><key>WA_PORT</key><string>8081</string></dict>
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

echo "4/4 Adding 'whatsapp2' (read-only) to the Claude app..."
python3 - "$CFG" "$BASE" <<'PY'
import json,shutil,sys,pathlib
p=pathlib.Path(sys.argv[1]);base=sys.argv[2]
shutil.copy(p,str(p)+".bak2")
c=json.loads(p.read_text());s=c.setdefault("mcpServers",{})
s["whatsapp2"]={"command":s["whatsapp"]["command"],"args":["--directory",base+"/whatsapp-mcp-server-2","run","main.py"]}
p.write_text(json.dumps(c,indent=2));print("   servers now:",", ".join(s))
PY
sleep 5
if launchctl print "gui/$(id -u)/$LABEL" | grep -q "state = running"; then
  echo ""; echo "DONE. Quit Claude (Cmd+Q) and reopen it, then tell Claude 'done'."
else
  echo ""; echo "PROBLEM: the second bridge didn't stay running. Last log lines:"; tail -20 "$BRIDGE_DIR/bridge.log"
fi
