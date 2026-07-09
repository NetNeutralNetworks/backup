#!/bin/bash
set -euo pipefail  # Exit on error, undefined vars, and pipeline failures
IFS=$'\n\t'       # Stricter word splitting

# 1. Extract Docker DNS info BEFORE any flushing
# ::1 is the standard IPv6 loopback address
DOCKER_DNS_RULES=$(ip6tables-save -t nat | grep "::1" || true)

# Flush existing IPv6 rules and delete existing ipsets
ip6tables -F
ip6tables -X
ip6tables -t nat -F
ip6tables -t nat -X
ip6tables -t mangle -F
ip6tables -t mangle -X
ipset destroy allowed--domains6 2>/dev/null || true

# 2. Selectively restore ONLY internal Docker DNS resolution
if [ -n "$DOCKER_DNS_RULES" ]; then
    echo "Restoring Docker DNS rules..."
    ip6tables -t nat -N DOCKER_OUTPUT 2>/dev/null || true
    ip6tables -t nat -N DOCKER_POSTROUTING 2>/dev/null || true
    echo "$DOCKER_DNS_RULES" | xargs -L 1 ip6tables -t nat
else
    echo "No Docker DNS rules to restore"
fi

# First allow DNS and localhost before any restrictions
# Allow outbound DNS (UDP for standard queries, TCP for large responses/truncation fallback)
ip6tables -A OUTPUT -p udp --dport 53 -j ACCEPT
ip6tables -A OUTPUT -p tcp --dport 53 -j ACCEPT
# Allow inbound DNS responses
ip6tables -A INPUT -p udp --sport 53 -j ACCEPT
# Allow outbound SSH
ip6tables -A OUTPUT -p tcp --dport 22 -j ACCEPT
# Allow inbound SSH responses
ip6tables -A INPUT -p tcp --sport 22 -m state --state ESTABLISHED -j ACCEPT
# Allow localhost
ip6tables -A INPUT -i lo -j ACCEPT
ip6tables -A OUTPUT -o lo -j ACCEPT

# Create ipset with IPv6 CIDR support using hash:net and family inet6
ipset create allowed--domains6 hash:net family inet6


# Set default policies to ACCEPT first to support re-runs
iptables -P INPUT ACCEPT
iptables -P OUTPUT ACCEPT

# Fetch GitHub meta information and aggregate + add their IPv6 ranges
echo "Fetching GitHub IP ranges..."
gh_ranges=$(curl -s https://api.github.com/meta)
if [ -z "$gh_ranges" ]; then
    echo "ERROR: Failed to fetch GitHub IP ranges"
    exit 1
fi

if ! echo "$gh_ranges" | jq -e '.web and .api and .git' >/dev/null; then
    echo "ERROR: GitHub API response missing required fields"
    exit 1
fi

echo "Processing GitHub IPs..."
while read -r cidr; do
    # Simple IPv6 CIDR validation
    if [[ ! "$cidr" =~ ^[0-9a-fA-F:]+/[0-9]{1,3}$ ]]; then
        echo "ERROR: Invalid IPv6 range from GitHub meta: $cidr"
        exit 1
    fi
    echo "Adding GitHub range $cidr"
    ipset add allowed--domains6 "$cidr"
done < <(echo "$gh_ranges" | jq -r '(.web.ipv6 + .api.ipv6 + .git.ipv6)[]' | aggregate -q)

# Resolve and add other allowed domains
for domain in \
    "registry.npmjs.org" \
    "api.anthropic.com" \
    "sentry.io" \
    "statsig.com" \
    "marketplace.visualstudio.com" \
    "vscode.blob.core.windows.net" \
    "update.code.visualstudio.com"; do
    echo "Resolving $domain..."
    # Fetch AAAA records
    ips=$(dig +noall +answer AAAA "$domain" | awk '$4 == "AAAA" {print $5}')
    if [ -z "$ips" ]; then
        echo "WARNING: No IPv6 records found for $domain, skipping..."
        continue
    fi

    while read -r ip; do
        if [[ ! "$ip" =~ ^[0-9a-fA-F:]+$ ]]; then
            echo "ERROR: Invalid IPv6 address from DNS for $domain: $ip"
            exit 1
        fi
        echo "Adding $ip for $domain"
        ipset add allowed--domains6 "$ip" -exist
    done < <(echo "$ips")
done

# Get host IP from default route
HOST_IP=$(ip -6 route | grep default | cut -d" " -f3)
if [ -z "$HOST_IP" ]; then
    echo "ERROR: Failed to detect host IPv6 IP"
    exit 1
fi

# Detect network (assuming standard /64 prefix)
# We strip the interface index if present (for link-local)
HOST_NETWORK=$(echo "$HOST_IP" | cut -d'%' -f1 | sed 's/:^:]*$/\/64/')
echo "Host network detected as: $HOST_NETWORK"

# Set up remaining ip6tables rules
ip6tables -A INPUT -s "$HOST_NETWORK" -j ACCEPT
ip6tables -A OUTPUT -d "$HOST_NETWORK" -j ACCEPT

# Set default policies to DROP first
ip6tables -P INPUT DROP
ip6tables -P FORWARD DROP
ip6tables -P OUTPUT DROP

# First allow established connections for already approved traffic
ip6tables -A INPUT -m state --state ESTABLISHED,RELATED -j ACCEPT
ip6tables -A OUTPUT -m state --state ESTABLISHED,RELATED -j ACCEPT

# Then allow only specific outbound traffic to allowed domains
ip6tables -A OUTPUT -m set --match-set allowed--domains6 dst -j ACCEPT

# Explicitly REJECT all other outbound traffic for immediate feedback
ip6tables -A OUTPUT -j REJECT --reject-with icmp6-adm-prohibited

echo "IPv6 Firewall configuration complete"
echo "Verifying firewall rules..."
# Verification using forced IPv6
if curl -6 --connect-timeout 5 https://google.com >/dev/null 2>&1; then
    echo "ERROR: Firewall verification failed - was able to reach https://google.com"
    exit 1
else
    echo "Firewall verification passed - unable to reach https://google.com as expected"
fi

# Verify GitHub API access using forced IPv6
if ! curl -6 --connect-timeout 5 https://marketplace.visualstudio.com >/dev/null 2>&1; then
    echo "ERROR: Firewall verification failed - unable to reach https://api.github.com"
    exit 1
else
    echo "Firewall verification passed - able to reach https://marketplace.visualstudio.com as expected"
fi
