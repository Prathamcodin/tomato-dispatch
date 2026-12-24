#!/bin/bash
# Creates the server on Azure, paid from the Azure for Students credit (no card). Run it in the Azure Cloud Shell
# (https://shell.azure.com, choose Bash), then follow the two steps it prints:
#
#   curl -fsSL https://raw.githubusercontent.com/Prathamcodin/tomato-dispatch/main/deploy/azure.sh -o azure.sh && bash azure.sh
#
# Student accounts may only use some regions, and not every region has every size free, so it tries them in order,
# nearest to India first, until one works. The same size can cost twice as much in the next region, so it looks up the
# price first and takes nothing above MOST_PER_DAY. Run it again if it was interrupted. To delete everything it made:
#   az group list --query "[?starts_with(name, 'tomato-')].name" -o tsv | xargs -I{} az group delete -n {} --yes --no-wait
set -uo pipefail

# Two whole processors first, then sizes that may only be busy for a while (B), and those with 4 GB last
SIZES="${SIZES:-Standard_D2as_v4 Standard_D2s_v3 Standard_B2as_v2 Standard_B2s_v2 Standard_B2als_v2 Standard_B2ls_v2 Standard_B2s}"
MOST_PER_DAY="${MOST_PER_DAY:-2.30}" # dollars, for the server alone. With its disk and its address, $100 then last 39 days
NEAREST="indiasouthcentral centralindia southindia southeastasia indonesiacentral uaenorth eastasia japaneast koreacentral japanwest"
MOST_REGIONS=6

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
# Without this, Ctrl+C would only end the step under way, and the next size would be tried
trap 'echo; echo "Stopped. Run it again to go on: a server that is there already is found."; exit 130' INT

per_day() { # <region> <size>: its published price in dollars a day, or nothing if there is none
  curl -fsSG --max-time 20 https://prices.azure.com/api/retail/prices --data-urlencode \
    "\$filter=serviceName eq 'Virtual Machines' and priceType eq 'Consumption' and armRegionName eq '$1' and armSkuName eq '$2'" |
    python3 -c '
import json, sys
others = ("Windows", "Spot", "Low Priority", "Cloud")
prices = [i["retailPrice"] for i in json.load(sys.stdin)["Items"] if not any(other in i["productName"] + i["skuName"] for other in others)]
print(f"{max(prices) * 24:.2f}" if prices else "")' 2> /dev/null
}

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

# A new account has to switch these on once. Until then every size in every region is refused as "QuotaExceeded".
for service in Compute Network Storage; do
  [ "$(az provider show -n "Microsoft.$service" --query registrationState -o tsv 2> /dev/null)" = Registered ] && continue
  echo "Switching on Microsoft.$service for this account (up to three minutes)"
  az provider register -n "Microsoft.$service" --wait --only-show-errors -o none &
done
wait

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
    cost=$(per_day "$region" "$size")
    if [ -z "$cost" ]; then echo "no (its price is not published)"; continue; fi
    if awk "BEGIN { exit !($cost > $MOST_PER_DAY) }"; then echo "no (\$$cost a day)"; continue; fi
    if error=$(az vm create -g "$group" -n tomato -l "$region" --size "$size" \
      --image Canonical:ubuntu-24_04-lts:server:latest --admin-username tomato --generate-ssh-keys \
      --public-ip-sku Standard --public-ip-address-allocation static --public-ip-address-dns-name "$name" --nsg-rule SSH \
      --os-disk-size-gb 32 --storage-sku StandardSSD_LRS --only-show-errors -o none 2>&1); then
      echo "created, \$$cost a day"
      az vm open-port -g "$group" -n tomato --port 80,443 --priority 900 --only-show-errors -o none
      ready "$group"
    fi
    echo "no ($(grep -oE 'SkuNotAvailable|QuotaExceeded|RequestDisallowedByAzure|RequestDisallowedByPolicy|OperationNotAllowed|InvalidParameter|NotAvailableForSubscription' <<< "$error" | head -1 || true))"
    grep -qE 'RequestDisallowed' <<< "$error" && break # the region itself is not allowed
  done
  az group delete -n "$group" --yes --no-wait 2> /dev/null
done
say "No region had a server for this account for \$$MOST_PER_DAY a day or less (MOST_PER_DAY=3 bash azure.sh allows more)."
echo "The last answer was: $(head -c 600 <<< "${error:-none}")"
exit 1
