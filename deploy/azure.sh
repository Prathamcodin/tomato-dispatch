#!/bin/bash
# Creates the server on Azure, paid from the Azure for Students credit (no card). Run it in the Azure Cloud Shell
# (https://shell.azure.com, choose Bash), then follow the two steps it prints:
#
#   curl -fsSL https://raw.githubusercontent.com/Prathamcodin/tomato-dispatch/main/deploy/azure.sh -o azure.sh && bash azure.sh
#
# Student accounts may only use some regions, and not every region has every size free, so it tries them in order,
# nearest to India first, until one works. Run it again if it was interrupted. To delete everything it made:
#   az group list --query "[?starts_with(name, 'tomato-')].name" -o tsv | xargs -I{} az group delete -n {} --yes --no-wait
set -uo pipefail

SIZES="${SIZES:-Standard_B2s_v2 Standard_B2as_v2 Standard_B2s Standard_B2ls_v2 Standard_D2s_v3 Standard_D2as_v5}"
NEAREST="centralindia southindia southeastasia uaenorth eastasia japaneast koreacentral japanwest"
MOST_REGIONS=6

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
az account show -o none 2> /dev/null || { echo "Please log in first: az login"; exit 1; }
echo "Subscription: $(az account show --query name -o tsv)"

ready() { # <group>: how to go on
  local ip name; ip=$(az vm show -d -g "$1" -n tomato --query publicIps -o tsv); name=$(az vm show -d -g "$1" -n tomato --query fqdns -o tsv)
  say "The server is ready: $ip"
  echo "Copy these two lines, one after the other:"
  echo
  echo "   ssh -o StrictHostKeyChecking=accept-new tomato@$ip"
  echo "   curl -fsSL https://raw.githubusercontent.com/Prathamcodin/tomato-dispatch/main/deploy/setup.sh -o setup.sh && sudo bash setup.sh"
  echo
  if [ -n "$name" ]; then
    echo "It asks for a web address. This server already has one, copy it from here:"
    echo
    echo "   $name"
    echo
    echo "(You would like a nicer one? On https://www.duckdns.org, log in with GitHub, add a name and set its current ip to $ip.)"
  else
    echo "It asks for a web address. On https://www.duckdns.org (log in with GitHub) add one and set its current ip to $ip."
  fi
  echo
  echo "If ssh is refused in a later Cloud Shell (it forgets its key), first run:"
  echo "   ssh-keygen -q -t rsa -N '' -f ~/.ssh/id_rsa <<< n; az vm user update -g $1 -n tomato -u tomato --ssh-key-value ~/.ssh/id_rsa.pub -o none"
  exit 0
}

existing=$(az vm list --query "[?name=='tomato' && starts_with(resourceGroup, 'tomato-')].resourceGroup | [0]" -o tsv 2> /dev/null)
if [ -z "$existing" ]; then existing=$(az vm list --query "[?name=='tomato' && starts_with(resourceGroup, 'TOMATO-')].resourceGroup | [0]" -o tsv 2> /dev/null); fi
if [ -n "$existing" ]; then echo "There is one already."; ready "$existing"; fi

say "Which regions may this account use?"
allowed=$(az policy assignment list --disable-scope-strict-match --query "[].parameters.listOfAllowedLocations.value[]" -o tsv 2> /dev/null | tr 'A-Z' 'a-z' | tr -d ' ' | sort -u)
regions=""
for region in $NEAREST $allowed; do # the near ones first, then whatever else is allowed
  case " $regions " in *" $region "*) continue ;; esac
  if [ -z "$allowed" ] || grep -qx "$region" <<< "$allowed"; then regions="$regions $region"; fi
done
regions=$(echo $regions | cut -d' ' -f1-$MOST_REGIONS)
echo "trying: $regions"
name="tomato-$(openssl rand -hex 3)" # becomes <name>.<region>.cloudapp.azure.com, and nobody else may have it already

for region in $regions; do
  group="tomato-$region"
  az group create -n "$group" -l "$region" -o none 2> /dev/null || { echo "$region: not allowed"; continue; }
  for size in $SIZES; do
    printf '%s, %s: ' "$region" "$size"
    if error=$(az vm create -g "$group" -n tomato -l "$region" --size "$size" \
      --image Canonical:ubuntu-24_04-lts:server:latest --admin-username tomato --generate-ssh-keys \
      --public-ip-sku Standard --public-ip-address-allocation static --public-ip-address-dns-name "$name" --nsg-rule SSH \
      --os-disk-size-gb 32 --storage-sku StandardSSD_LRS --only-show-errors -o none 2>&1); then
      echo "created"
      az vm open-port -g "$group" -n tomato --port 80,443 --priority 900 --only-show-errors -o none
      ready "$group"
    fi
    echo "no ($(grep -oE 'SkuNotAvailable|QuotaExceeded|RequestDisallowedByAzure|RequestDisallowedByPolicy|OperationNotAllowed|InvalidParameter|NotAvailableForSubscription' <<< "$error" | head -1 || true))"
    grep -qE 'RequestDisallowed' <<< "$error" && break # the region itself is not allowed
  done
  az group delete -n "$group" --yes --no-wait 2> /dev/null
done
say "No region had a server for this account."
echo "The last answer was: $(head -c 600 <<< "${error:-none}")"
exit 1
