#!/bin/bash
# Installs Tomato on a fresh Ubuntu or Debian server, with HTTPS, in a few minutes:
#
#   curl -fsSL https://raw.githubusercontent.com/Prathamcodin/tomato-dispatch/main/deploy/setup.sh -o setup.sh
#   sudo bash setup.sh
#
# Secrets are created here and stay here, in /opt/tomato/deploy/.env (readable by root only). Run it again at any time:
# it keeps the settings and updates to the newest version.
set -euo pipefail

REPO=https://github.com/Prathamcodin/tomato-dispatch.git
DIR=/opt/tomato
ENV_FILE=$DIR/deploy/.env

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
[ "$(id -u)" = 0 ] || { echo "Please run it as root: sudo bash $0"; exit 1; }

# A new server spends its first minutes updating itself, and only one program at a time can install things: wait for it.
APT_CONFIG=$(mktemp); export APT_CONFIG DEBIAN_FRONTEND=noninteractive # for apt-get here and in Docker's own script
echo 'DPkg::Lock::Timeout "600";' > "$APT_CONFIG"; chmod 644 "$APT_CONFIG"; trap 'rm -f "$APT_CONFIG"' EXIT
apt() {
  local said told=
  for _ in $(seq 120); do
    if said=$(apt-get -y -qq "$@" 2>&1 > /dev/null); then return 0; fi
    [[ "$said" == *"Could not get lock"* ]] || break
    [ -n "$told" ] || echo "This server is still updating itself. Waiting until it is done ..."
    told=yes; sleep 5
  done
  echo "$said"; return 1
}

say "1/5  Docker"
if ! command -v docker > /dev/null || ! docker compose version > /dev/null 2>&1; then
  apt update
  apt install ca-certificates curl git openssl
  for _ in 1 2 3; do curl -fsSL https://get.docker.com | sh > /dev/null && break; sleep 15; done
fi
command -v git > /dev/null || apt install git
docker --version

say "2/5  Firewall"
# Some images (Oracle's) block everything but SSH in the server itself, on top of the cloud's own firewall.
rules=$(iptables -S INPUT 2> /dev/null || true)
if [[ "$rules" == *"-j REJECT"* ]]; then
  iptables -C INPUT -p tcp -m multiport --dports 80,443 -j ACCEPT 2> /dev/null || iptables -I INPUT 1 -p tcp -m multiport --dports 80,443 -j ACCEPT
  iptables -C INPUT -p udp --dport 443 -j ACCEPT 2> /dev/null || iptables -I INPUT 1 -p udp --dport 443 -j ACCEPT
  command -v netfilter-persistent > /dev/null && netfilter-persistent save > /dev/null
fi
echo "ports 80 and 443 are open on this server (the cloud's firewall has to allow them too)"

say "3/5  Code"
[ -d "$DIR/.git" ] || git clone --quiet "$REPO" "$DIR"
git --no-pager -C "$DIR" log -1 --format='%h %s'

say "4/5  Settings"
if [ ! -f "$ENV_FILE" ]; then
  address=$(curl -4 -fsS --max-time 10 https://api.ipify.org || curl -4 -fsS --max-time 10 https://ifconfig.me)
  default_site="${address//./-}.sslip.io"
  echo "This server's address is $address."
  echo "Its web address: on Azure the one that azure.sh showed you (tomato-....cloudapp.azure.com). Anywhere else a free name from"
  echo "https://www.duckdns.org (log in with GitHub, add a name, set its current ip to $address)."
  read -r -p "Web address (Enter for $default_site): " site < /dev/tty
  site="${site#http://}"; site="${site#https://}"; site="${site%%/*}"; site="${site:-$default_site}"
  # The certificate is only given out when the name already leads here, and after a few failures not at all for an hour.
  while leads_to=$(getent ahostsv4 "$site" | awk 'NR == 1 { print $1 }'); [ "$leads_to" != "$address" ]; do
    echo "$site leads to ${leads_to:-nowhere}, not to this server. Is it spelled right? On duckdns.org, set its current ip to $address, wait a minute,"
    read -r -p "then press Enter to look again (or type skip): " answer < /dev/tty
    [ "$answer" != skip ] || break
  done
  while [ -z "${admin_email:-}" ]; do read -r -p "Admin email: " admin_email < /dev/tty; done
  read -r -s -p "Gemini API key (free; nothing is shown; Enter to add it later): " gemini_key < /dev/tty; echo
  read -r -s -p "Groq API key (free; nothing is shown; Enter to add it later): " groq_key < /dev/tty
  echo
  echo "If something breaks, this server can send a message to your phone through ntfy.sh (free, no account)."
  read -r -p "Do you want that? [Y/n] " alerts < /dev/tty
  admin_password=$(openssl rand -base64 18 | tr -d '/+=')
  umask 077
  {
    echo "SITE=$site"
    echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)"
    echo "JWT_SECRET=$(openssl rand -hex 48)"
    echo "ADMIN_EMAIL=$admin_email"
    echo "ADMIN_PASSWORD=$admin_password"
    echo "METRICS_TOKEN=$(openssl rand -hex 24)"
    if [[ ! "$alerts" =~ ^[Nn] ]]; then echo "ALERT_URL=https://ntfy.sh/tomato-$(openssl rand -hex 12)"; fi
    echo "EVAL_MODE=true"
    echo "WEBHOOK_SECRET=whsec_aiopen_r2_test"
    if [ -n "$gemini_key" ]; then echo "GEMINI_API_KEY=$gemini_key"; fi
    if [ -n "$groq_key" ]; then echo "GROQ_API_KEY=$groq_key"; fi
  } > "$ENV_FILE"
  echo "saved in $ENV_FILE"
else
  echo "kept $ENV_FILE"
fi
chmod 600 "$ENV_FILE"

say "5/5  Start (the first build takes a few minutes)"
ln -sf "$DIR/deploy/tomato.sh" /usr/local/bin/tomato
"$DIR/deploy/tomato.sh" update
site=$(grep '^SITE=' "$ENV_FILE" | cut -d= -f2-)
for _ in $(seq 90); do
  if curl -fsS --max-time 5 "https://$site/readyz" > /dev/null 2>&1; then ready=yes; break; fi
  sleep 2
done
if [ -z "${ready:-}" ]; then
  echo "Not answering at https://$site yet. If this does not change within a few minutes, check that the cloud's firewall"
  echo "allows ports 80 and 443, and: sudo tomato logs"
  exit 1
fi
say "Tomato is live"
echo "  API and docs   https://$site/docs"
echo "  Live map       https://$site/live"
echo "  Ops (admin)    https://$site/ops"
echo "  Admin login    $(grep '^ADMIN_EMAIL=' "$ENV_FILE" | cut -d= -f2-) / $(grep '^ADMIN_PASSWORD=' "$ENV_FILE" | cut -d= -f2-)"
if grep -q '^ALERT_URL=https://ntfy.sh/' "$ENV_FILE"; then
  echo "  Alerts         install the ntfy app and subscribe to $(sed -n 's#^ALERT_URL=https://ntfy.sh/##p' "$ENV_FILE")"
fi
echo "  From now on    sudo tomato status | logs | backup | restore | update | rollback"
grep -qE '^(GEMINI|GROQ)_API_KEY=' "$ENV_FILE" || echo "  AI support     our own model only. To add Gemini or Groq: sudo tomato ai-keys"
