import csv
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import yaml
from netmiko import ConnectHandler



def load_policy(path="desired_state.yaml"):
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)



def parse_inventory(path="inventory.yaml"):
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f)


    all_vars = data.get("all", {}).get("vars", {})
    default_user = all_vars.get("ansible_user", "admin")
    default_pass = all_vars.get("ansible_password", "cisco")
    default_secret = all_vars.get("ansible_become_password", "python")


    devices = []
    children = data.get("all", {}).get("children", {})


    for group_name, group_data in children.items():
        role = "router" if "router" in group_name.lower() else "switch"
        hosts = group_data.get("hosts", {}) or {}
        for host_name, host_vars in hosts.items():
            host_vars = host_vars or {}
            ip = host_vars.get("ansible_host")
            if not ip:
                continue
            devices.append({
                "name": host_name,
                "role": role,
                "ip": ip,
                "netmiko": {
                    "device_type": "cisco_ios",
                    "host": ip,
                    "username": host_vars.get("ansible_user", default_user),
                    "password": host_vars.get("ansible_password", default_pass),
                    "secret": host_vars.get("ansible_become_password", default_secret),
                    "fast_cli": False,
                },
            })
    return devices



def check_hostname(prompt_text, dev_name, xyz):
    expected = f"{dev_name}-{xyz}"
    actual = (prompt_text or "").strip().rstrip("#>").strip()
    status = "COMPLIANT" if actual == expected else "DRIFT"
    return {
        "code": "GS-01",
        "item": "hostname",
        "expected": expected,
        "actual": actual or "missing",
        "status": status,
    }



def check_syslog(running_cfg, syslog_ip):
    expected = f"logging host {syslog_ip}"
    found = any(line.strip() == expected for line in (running_cfg or "").splitlines())
    status = "COMPLIANT" if found else "DRIFT"
    return {
        "code": "GS-02",
        "item": "syslog",
        "expected": expected,
        "actual": expected if found else "missing",
        "status": status,
    }



def check_loopback(conn, running_cfg, policy):
    lp = policy["router_policy"]["loopback"]
    lp_name = lp["name"]
    exp_ip = lp["ip"]
    exp_desc = lp["description"]
    expected = f"up + {exp_ip} + {exp_desc}"


    intf_out = conn.send_command(f"show interfaces {lp_name}")
    line_proto_ok = bool(re.search(r"line protocol is up", intf_out, re.IGNORECASE))
    admin_down = bool(re.search(r"administratively down", intf_out, re.IGNORECASE))


    block_match = re.search(
        rf"^interface {re.escape(lp_name)}\s*\n(.*?)(?=^interface |\Z)",
        running_cfg or "",
        re.MULTILINE | re.DOTALL,
    )
    block = block_match.group(1) if block_match else ""


    ip_ok = bool(re.search(rf"\bip address {re.escape(exp_ip)}\b", block))
    desc_ok = bool(re.search(rf"\bdescription {re.escape(exp_desc)}\b", block))


    actual_parts = []
    if admin_down or not line_proto_ok:
        actual_parts.append("shutdown")
    else:
        actual_parts.append("up")


    desc_match = re.search(r"^\s*description\s+(.+)$", block, re.MULTILINE)
    actual_parts.append(f"desc={desc_match.group(1).strip()}" if desc_match else "desc=missing")

    ip_match = re.search(r"^\s*ip address\s+(\S+)\s+\S+", block, re.MULTILINE)
    actual_parts.append(f"ip={ip_match.group(1).strip()}" if ip_match else "ip=missing")


    actual = ", ".join(actual_parts)
    status = "COMPLIANT" if (line_proto_ok and not admin_down and ip_ok and desc_ok) else "DRIFT"
    return {
        "code": "GS-03",
        "item": lp_name,
        "expected": expected,
        "actual": actual,
        "status": status,
    }



def check_vlan(conn, policy):
    vlan_cfg = policy["switch_policy"]["critical_vlan"]
    vlan_id = str(vlan_cfg["id"])
    exp_name = vlan_cfg["name"]
    expected = f"VLAN {vlan_id} ({exp_name})"


    out = conn.send_command(f"show vlan id {vlan_id}")
    if "not found" in out.lower() or not re.search(rf"^\s*{re.escape(vlan_id)}\s+", out, re.MULTILINE):
        return {
            "code": "GS-04",
            "item": f"VLAN {vlan_id}",
            "expected": expected,
            "actual": "missing",
            "status": "DRIFT",
        }


    m = re.search(rf"^\s*{re.escape(vlan_id)}\s+(\S+)\s+", out, re.MULTILINE)
    actual_name = m.group(1).strip() if m else "unknown"
    status = "COMPLIANT" if actual_name == exp_name else "DRIFT"
    actual = actual_name if status == "COMPLIANT" else f"renamed to {actual_name}"
    return {
        "code": "GS-04",
        "item": f"VLAN {vlan_id}",
        "expected": expected,
        "actual": actual,
        "status": status,
    }



def poll_device(dev, policy):
    xyz = str(policy["npm_xyz"])
    syslog_ip = str(policy["syslog_server"])
    try:
        with ConnectHandler(**dev["netmiko"]) as conn:
            if dev["netmiko"].get("secret"):
                conn.enable()
            prompt = conn.find_prompt()
            run_cfg = conn.send_command("show running-config")


            checks = [
                check_hostname(prompt, dev["name"], xyz),
                check_syslog(run_cfg, syslog_ip),
            ]
            if dev["role"] == "router":
                checks.append(check_loopback(conn, run_cfg, policy))
            else:
                checks.append(check_vlan(conn, policy))


            return dev["name"], checks, None
    except Exception as exc:
        return dev["name"], [], str(exc)



def poll_all(devices, policy):
    workers = max(1, int(policy.get("guardian", {}).get("max_workers", len(devices) or 1)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(poll_device, dev, policy) for dev in devices]
        return [f.result() for f in futures]



def ensure_csv(csv_path):
    if not os.path.exists(csv_path) or os.path.getsize(csv_path) == 0:
        with open(csv_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow([
                "timestamp", "cycle", "device", "code", "item",
                "expected", "actual", "status", "action"
            ])



def append_csv_rows(csv_path, rows):
    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerows(rows)



def main():
    policy = load_policy("desired_state.yaml")
    devices = parse_inventory("inventory.yaml")
    xyz = str(policy["npm_xyz"])
    poll_interval = int(policy.get("guardian", {}).get("poll_interval", 15))
    csv_path = f"monitoring_log_{xyz}.csv"


    ensure_csv(csv_path)
    print(f"[GUARDIAN-{xyz}] monitoring {', '.join(d['name'] for d in devices)} every {poll_interval}s")


    cycle = 0
    while True:
        cycle += 1
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        t0 = time.monotonic()
        results = poll_all(devices, policy)
        elapsed = time.monotonic() - t0


        print(f"[{ts}] cycle {cycle}")
        csv_rows = []
        for dev_name, checks, err in results:
            if err:
                print(f"[UNREACHABLE] {dev_name}: {err}")
                csv_rows.append([
                    ts, cycle, dev_name, "CONN", "ssh",
                    "reachable", "UNREACHABLE", "UNREACHABLE", "NONE"
                ])
                continue


            for chk in checks:
                tag = "[OK]" if chk["status"] == "COMPLIANT" else "[DRIFT]"
                print(f"{tag} {dev_name} {chk['code']} {chk['item']}: expected {chk['expected']}, actual {chk['actual']}")
                csv_rows.append([
                    ts, cycle, dev_name, chk["code"], chk["item"],
                    chk["expected"], chk["actual"], chk["status"], "NONE"
                ])


        append_csv_rows(csv_path, csv_rows)
        print(f"polled {len(devices)} devices in {elapsed:.1f}s")
        time.sleep(poll_interval)



if __name__ == "__main__":
    main()
