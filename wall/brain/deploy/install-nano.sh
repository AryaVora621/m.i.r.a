#!/bin/sh
# Install mira-brain on nano (run as a sudo user, from a checkout with both wall/ and shared/ copied to the machine):
#   sh brain/deploy/install-nano.sh WALL_DIR
# Copies the code to /opt/mira-brain (root-owned), the config to /home/agent/.config/mira-brain/config.json (only if
# absent) and the three tokens by path, never printing them: the listener's brain.token (the service's own bearer;
# both sides must hold the same value), and Agent OS's briefs and quick tokens. Installs the unit; starting it is a
# separate step (systemctl enable --now mira-brain).
set -eu
WALL="$1"
CFG=/home/agent/.config/mira-brain
BUNDLE=$(mktemp)
trap 'rm -f "$BUNDLE"' EXIT HUP INT TERM
python3 "$WALL/brain/deploy/package.py" "$WALL" "$BUNDLE"
sudo install -d -m 0755 -o root -g root /opt/mira-brain
sudo tar -xf "$BUNDLE" -C /opt/mira-brain
sudo chown -R root:root /opt/mira-brain/wall /opt/mira-brain/shared
sudo install -d -m 0700 -o agent -g agent "$CFG"
sudo test -e "$CFG/config.json" || sudo install -m 0600 -o agent -g agent "$WALL/brain/deploy/brain.nano.json" "$CFG/config.json"
sudo install -m 0400 -o agent -g agent /home/mira/.config/mira/brain.token "$CFG/token"
sudo install -m 0400 -o agent -g agent /opt/agent-os/data/briefs_token.txt "$CFG/briefs.token"
sudo install -m 0400 -o agent -g agent /opt/agent-os/data/quick_token.txt "$CFG/quick.token"
sudo install -m 0644 -o root -g root "$WALL/brain/deploy/mira-brain.service" /etc/systemd/system/mira-brain.service
sudo systemctl daemon-reload
echo "installed; start with: sudo systemctl enable --now mira-brain"
