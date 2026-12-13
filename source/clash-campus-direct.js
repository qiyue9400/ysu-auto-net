// YSU-AUTONET-MANAGED-v3.5: only campus authentication routing and DNS.
function ysuCampusDirect(config) {
  const rules = [
    "DOMAIN-SUFFIX,ysu.edu.cn,DIRECT",
    "IP-CIDR,124.124.124.124/32,DIRECT,no-resolve"
  ];
  config.rules = rules.concat((config.rules || []).filter(x => !rules.includes(x)));
  config.dns = config.dns || {};
  const dns = config.dns;
  if (!dns["fake-ip-filter-mode"] || dns["fake-ip-filter-mode"] === "blacklist") {
    const filter = dns["fake-ip-filter"] || [];
    if (!filter.includes("+.ysu.edu.cn")) filter.push("+.ysu.edu.cn");
    dns["fake-ip-filter"] = filter;
  }
  dns["nameserver-policy"] = dns["nameserver-policy"] || {};
  dns["nameserver-policy"]["+.ysu.edu.cn"] = ["202.206.240.12", "202.206.240.13"];
  if (config.tun) {
    const exclude = config.tun["route-exclude-address"] || [];
    ["124.124.124.124/32", "202.206.240.12/32", "202.206.240.13/32"].forEach(x => {
      if (!exclude.includes(x)) exclude.push(x);
    });
    config.tun["route-exclude-address"] = exclude;
  }
  return config;
}
