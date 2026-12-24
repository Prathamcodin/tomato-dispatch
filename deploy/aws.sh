#!/bin/bash
# Creates the server on AWS, paid from the 100 dollars that every new account gets. (Most people need no card for that, and in
# India UPI will do.) Run it in the AWS CloudShell, https://ap-south-1.console.aws.amazon.com/cloudshell, then follow the steps
# it prints:
#
#   curl -fsSL https://raw.githubusercontent.com/Prathamcodin/tomato-dispatch/main/deploy/aws.sh -o aws.sh && bash aws.sh
#
# AWS's free plan allows only a few types of server. The first one here has 2 CPUs and 4 GB, and with its address and its disk
# it needs about 2.30 dollars a day: the credit lasts for six weeks. Run it again if it was interrupted, it goes on with what is
# there. To delete everything it made:  bash aws.sh delete
set -uo pipefail

export AWS_DEFAULT_REGION="${REGION:-ap-south-1}" AWS_PAGER="" # Mumbai
TYPES="${TYPES:-c7i-flex.large m7i-flex.large t3.small}"
UBUNTU=/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id
ALIVE=Name=instance-state-name,Values=pending,running,stopping,stopped

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
ask() { local said; said=$(aws "$@" --output text 2> /dev/null); [ "$said" = None ] || printf %s "$said"; } # nothing, if there is nothing
tagged() { echo "ResourceType=$1,Tags=[{Key=Name,Value=tomato}]"; }
server() { ask ec2 describe-instances --filters Name=tag:Name,Values=tomato "$ALIVE" --query 'Reservations[0].Instances[0].InstanceId'; }
address() { ask ec2 describe-addresses --filters Name=tag:Name,Values=tomato --query "Addresses[0].$1"; }
rules() { ask ec2 describe-security-groups --filters Name=group-name,Values=tomato --query 'SecurityGroups[0].GroupId'; }

aws sts get-caller-identity > /dev/null || { echo "Please run this in the AWS CloudShell, or log in first."; exit 1; }

if [ "${1:-}" = delete ]; then
  id=$(server); if [ -n "$id" ]; then aws ec2 terminate-instances --instance-ids "$id" > /dev/null && aws ec2 wait instance-terminated --instance-ids "$id"; fi
  ip=$(address AllocationId); [ -z "$ip" ] || aws ec2 release-address --allocation-id "$ip"
  group=$(rules); [ -z "$group" ] || aws ec2 delete-security-group --group-id "$group" > /dev/null
  echo "Everything is deleted."; exit 0
fi

id=$(server)
if [ -n "$id" ]; then echo "There is one already."; aws ec2 start-instances --instance-ids "$id" > /dev/null; else
  say "1/3  Who may reach it: everybody, on the ports for the web (80, 443) and for ssh (22)"
  group=$(rules)
  if [ -z "$group" ]; then
    network=$(ask ec2 describe-vpcs --filters Name=is-default,Values=true --query 'Vpcs[0].VpcId')
    [ -n "$network" ] || network=$(ask ec2 create-default-vpc --query Vpc.VpcId)
    group=$(aws ec2 create-security-group --group-name tomato --description "Tomato: web and ssh" --vpc-id "$network" --query GroupId --output text) || exit 1
  fi
  for port in "tcp 22" "tcp 80" "tcp 443" "udp 443"; do # "exists already" is fine
    aws ec2 authorize-security-group-ingress --group-id "$group" --protocol "${port% *}" --port "${port#* }" --cidr 0.0.0.0/0 > /dev/null 2>&1
  done
  echo "$group"

  say "2/3  The server"
  image=$(ask ssm get-parameter --name "$UBUNTU" --query Parameter.Value) # Canonical keeps the newest one there
  [ -n "$image" ] || image=$(ask ec2 describe-images --owners 099720109477 --query 'sort_by(Images, &CreationDate)[-1].ImageId' \
    --filters 'Name=name,Values=ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*')
  [ -n "$image" ] || { echo "Ubuntu was not found in $AWS_DEFAULT_REGION."; exit 1; }
  for type in $TYPES; do
    # Not every data centre of the region has every type
    for place in $(ask ec2 describe-subnets --filters Name=default-for-az,Values=true --query 'Subnets[].SubnetId'); do
      printf '%s, %s: ' "$type" "$place"
      if id=$(aws ec2 run-instances --image-id "$image" --instance-type "$type" --subnet-id "$place" --security-group-ids "$group" \
        --associate-public-ip-address --block-device-mappings 'DeviceName=/dev/sda1,Ebs={VolumeSize=30,VolumeType=gp3}' \
        --metadata-options HttpTokens=required,HttpPutResponseHopLimit=1 \
        --tag-specifications "$(tagged instance)" "$(tagged volume)" --query 'Instances[0].InstanceId' --output text 2> /tmp/said); then
        echo "created"; break 2
      fi
      id=; echo "no ($(grep -oE '\([A-Za-z]+\)' /tmp/said | head -1 | tr -d '()'))"
    done
  done
  [ -n "$id" ] || { say "AWS gave us no server. Its last answer:"; cat /tmp/said; echo "A new account sometimes needs a few hours before it may start one: try again later."; exit 1; }
fi

say "3/3  An address that stays the same"
aws ec2 wait instance-running --instance-ids "$id"
ip=$(address PublicIp)
[ -n "$ip" ] || ip=$(aws ec2 allocate-address --domain vpc --tag-specifications "$(tagged elastic-ip)" --query PublicIp --output text) || exit 1
aws ec2 associate-address --instance-id "$id" --allocation-id "$(address AllocationId)" > /dev/null || exit 1

say "The server is ready: $ip"
echo "1. It needs a name. On https://www.duckdns.org, log in with GitHub, add one (for example tomato-dispatch) and set its"
echo "   current ip to $ip"
echo "2. Then copy these two lines, one after the other. The first one asks whether you trust this server: type yes. If it is"
echo "   refused, wait a minute and try again."
echo
echo "   aws ec2-instance-connect ssh --region $AWS_DEFAULT_REGION --os-user ubuntu --instance-id $id"
echo "   curl -fsSL https://raw.githubusercontent.com/Prathamcodin/tomato-dispatch/main/deploy/setup.sh -o setup.sh && sudo bash setup.sh"
echo
echo "3. When it asks for the web address, type the name, for example tomato-dispatch.duckdns.org"
